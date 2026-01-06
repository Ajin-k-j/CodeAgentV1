from typing import TypedDict, List, Dict, Any, Annotated
from langgraph.graph import StateGraph, END
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph.message import add_messages
from langchain_core.messages import HumanMessage, AIMessage, BaseMessage
from langchain_google_genai import ChatGoogleGenerativeAI
from firebase_client import firebase_client
from extractor import extractor
from datetime import datetime
import os
import json
from dotenv import load_dotenv

load_dotenv()

# Define State
class AgentState(TypedDict):
    messages: Annotated[List[BaseMessage], add_messages]
    context_docs: List[Dict[str, Any]]
    user_intent: str
    answer: str
    used_kb: bool
    source_ids: List[str]
    needs_learning: bool
    learner_asked: bool
    previous_query: str
    previous_answer: str

# Initialize LLM
llm = ChatGoogleGenerativeAI(
    model="gemini-2.0-flash-exp", 
    temperature=0,
    google_api_key=os.getenv("GEMINI_API_KEY")
)

# --- Nodes ---

def classify_intent_node(state: AgentState):
    """Classify user intent and detect learner confirmations."""
    query = state["messages"][-1].content
    messages = state["messages"]
    
    print(f"\n=== CLASSIFIER DEBUG ===")
    print(f"Current query: {query}")
    print(f"Current query: {query}")
    print(f"Total messages in history: {len(messages)}")
    
    # 1. Check for correction/improvement intent (Global check)
    correction_prompt = f"""
User Message: "{query}"

Is the user providing a CORRECTION or IMPROVEMENT to the PREVIOUS code/answer?
Key distinctions:
- "Fix the join" -> YES (Correction)
- "This code is wrong" -> YES (Correction)
- "Save this" -> YES (Correction/Feedback)
- "Start a new query" -> NO (New Request)
- "How do I..." -> NO (New Request)
- "Give me a query for..." -> NO (New Request)

Answer ONLY: yes or no
"""         
    try:
        resp = llm.invoke(correction_prompt)
        is_correction = resp.content.strip().lower() in ['yes', 'y']
        if is_correction:
            print(f"Correction/Improvement detected from user.")
            return {"user_intent": "correction"}
    except Exception as e:
        print(f"Correction detection error: {e}")
        pass

    # 2. Check for Confirmation (Did the answer work?)


    if len(messages) >= 2:
        last_ai_msg = messages[-2]
        if isinstance(last_ai_msg, AIMessage):
            has_learner_prompt = "💡 Learner Agent" in last_ai_msg.content
            if has_learner_prompt:
                # Logic for confirmation...
                confirmation_prompt = f"""
The user was asked if a general knowledge answer worked for them.
User's response: "{query}"

Is the user confirming that the answer worked/was correct/helpful?
Confirmations: "yes", "correct", "worked", "it worked", "that's right", "perfect", "yes it's correct", etc.

Answer ONLY: yes or no
"""

                # Add history context for better confirmation detection if available
                history_context = ""
                start_idx = max(0, len(messages) - 5)
                for i, msg in enumerate(messages[start_idx:-1]):
                    role = "User" if isinstance(msg, HumanMessage) else "Assistant"
                    history_context += f"{role}: {msg.content}\n"
                    
                prompt_with_history = f"""
Recent Conversation History:
{history_context}

{confirmation_prompt}
"""
                try:
                    response = llm.invoke(prompt_with_history)
                    is_confirmation = response.content.strip().lower() in ['yes', 'y']
                    print(f"LLM confirmation check result: {response.content.strip().lower()}")
                    print(f"Is confirmation: {is_confirmation}")
                    
                    if is_confirmation:
                        # Extract previous query and answer from history
                        if len(messages) >= 3:
                            ai_msg_with_learner = last_ai_msg.content
                            
                            # Split at the learner separator
                            if "\n---\n" in ai_msg_with_learner:
                                actual_answer = ai_msg_with_learner.split("\n---\n")[0].strip()
                            elif "---" in ai_msg_with_learner and "💡 Learner Agent" in ai_msg_with_learner:
                                actual_answer = ai_msg_with_learner.split("---")[0].strip()
                            else:
                                learner_start = ai_msg_with_learner.find("💡 Learner Agent")
                                if learner_start > 0:
                                    actual_answer = ai_msg_with_learner[:learner_start].strip()
                                else:
                                    actual_answer = ai_msg_with_learner
                            
                            original_query = messages[-3].content if len(messages) >= 3 else ""
                            
                            print(f"Extracted original query: {original_query[:50]}...")
                            print(f"Extracted answer: {actual_answer[:50]}...")
                            
                            return {
                                "user_intent": "learner_confirmation",
                                "previous_query": original_query,
                                "previous_answer": actual_answer
                            }
                except Exception as e:
                    print(f"Error in confirmation detection: {e}")
                    pass
    
    # Normal intent classification
    prompt = f"""
Classify this user message into ONE intent:
- greeting: Simple greetings, pleasantries, thanking
- general_chat: General conversation, small talk, vague questions
- clarification: Clarify previous response or follow-up questions
- correction: User is correcting the agent or providing an improved solution to remember
- technical: Hybris, SAP Commerce, FlexSearch, Impex, Groovy, technical solutions

User Message: "{query}"

Return only one word: greeting, general_chat, clarification, correction, or technical
"""
    
    try:
        response = llm.invoke(prompt)
        intent = response.content.strip().lower()
        if intent not in ['greeting', 'general_chat', 'clarification', 'correction', 'technical']:
            intent = 'technical'
    except:
        intent = 'technical'
    
    print(f"Final intent: {intent}\n")
    return {"user_intent": intent}

def retrieve_node(state: AgentState):
    """Fetch KB documents using semantic matching."""
    query = state["messages"][-1].content
    index = firebase_client.fetch_index()
    
    if not index:
        return {"context_docs": []}

    index_str = "\n".join([
        f"ID: {item['id']}\nTitle: {item['title']}\nTags: {', '.join(item['tags']) if item['tags'] else 'none'}\nSummary: {item.get('summary', 'N/A')}\n"
        for item in index
    ])
    
    prompt = f"""
You are a semantic search expert for Hybris/SAP Commerce queries.

User Query: "{query}"

Available Documents (with summaries):
{index_str}

Task: Select the top 5 most relevant Document IDs that could help answer this query.

Matching Guidelines:
- Match on semantic meaning using title, tags, AND summary
- "product query" matches "Product", "flexsearch", "product status", etc.
- Use summary to understand what lengthy code does
- LIMIT to top 5 documents max.
- ENTITY SPECIFICITY: If user asks for "Order", do NOT select "Product" documents unless they mention Orders.
- If documents are NOT relevant to the specific requested entity, return empty list [].
- Failure to filter irrelevant docs causes hallucinations.

Output ONLY a JSON array of document IDs (max 5). No explanation.
Format: ["id1", "id2", "id3", "id4", "id5"]
"""
    
    try:
        response = llm.invoke(prompt)
        content = response.content.replace("```json", "").replace("```", "").strip()
        selected_ids = json.loads(content)
        if not isinstance(selected_ids, list):
            selected_ids = []
    except Exception as e:
        print(f"Retrieval error: {e}")
        selected_ids = []
        
    full_docs = firebase_client.fetch_documents(selected_ids)
    return {"context_docs": full_docs}

def generate_node(state: AgentState):
    """Generate response using KB or general knowledge."""
    query = state["messages"][-1].content
    docs = state.get("context_docs", [])
    
    context_str = ""
    source_ids = []
    
    if docs:
        for doc in docs:
            source_ids.append(doc['id'])
            context_str += f"\n--- Document (ID: {doc['id']}, Status: {doc.get('status', 'unverified')}) ---\n"
            context_str += f"Title: {doc['title']}\nContent:\n{doc.get('content', '')}\n"
            if doc.get('status') == 'unverified':
                context_str += "⚠️ WARNING: THIS DOCUMENT IS UNVERIFIED.\n"
    
    has_kb_context = len(docs) > 0
    
    # Build conversation history context
    history_context = ""
    # DEBUG: Check if history is accumulating
    print(f"DEBUG: Generating response. Total messages in state: {len(state['messages'])}")
    
    start_idx = max(0, len(state["messages"]) - 6)
    for msg in state["messages"][start_idx:-1]:
        role = "User" if isinstance(msg, HumanMessage) else "Assistant"
        history_context += f"{role}: {msg.content}\n"

    if has_kb_context:
        prompt = f"""
You are an expert Hybris Developer Agent. Be CONCISE and DIRECT.

Conversation History:
{history_context}

User Query: "{query}"

Knowledge Base Context:
{context_str}

Instructions:
1. RELEVANCE CHECK:
   - Check if the provided KB Context *actually* covers the user's specific request.
   - Example: If user asks for "Orders" but KB only has "Products", the KB is IRRELEVANT.
   - If KB is irrelevant, ignore it, answer using General Knowledge, and START with: "⚠️ **Note: This answer is based on general knowledge, not from the Knowledge Base.**"

2. CITATIONS (Only if using KB):
   - You MUST cite the Source ID for every piece of information used from the KB.
   - Format: [Source: doc_id]
   - If using multiple docs, list ALL: [Source: doc_id_1, doc_id_2]
   - Place citations at the end of referenced sentences/code.

3. UNVERIFIED DOCS:
   - If using an unverified document, you MUST warn: "⚠️ Warning: Document [ID] is unverified."

4. Format:
   - Professional, concise.
   - Use Markdown.
   - ```sql for FlexSearch.

Response:
"""
    else:
        prompt = f"""
You are an expert Hybris Developer Agent. Be CONCISE and DIRECT.

Conversation History:
{history_context}

User Query: "{query}"

⚠️ IMPORTANT: The Knowledge Base does not contain information about this query.

Instructions:
1. Start with: "⚠️ **Note: This answer is based on general knowledge, not from the Knowledge Base.**"
2. Provide answer based on Hybris/SAP Commerce knowledge
3. **PERSONALIZATION**: You CAN remember and use the user's name or details if they provided them in the chat history.
4. **DEFAULT TO FLEXSEARCH QUERIES** - Always use FlexSearch SQL syntax, NOT Java/Groovy code
5. **MAINTAIN CONTEXT**: Use the Conversation History to understand follow-up requests.
6. Be CONCISE - provide only the query/code needed, minimal explanation
6. Format: ```sql for FlexSearch queries
7. Map terms correctly: 'product table' → Product item type, 'order' → Order item type

Example FlexSearch format:
```sql
SELECT {{p:pk}} FROM {{Product as p}} WHERE ...
```

Response:
"""
    
    response = llm.invoke(prompt)
    answer_content = response.content
    
    return {
        "answer": answer_content,
        "messages": [AIMessage(content=answer_content)],
        "used_kb": has_kb_context,
        "source_ids": source_ids,
        "needs_learning": not has_kb_context or state.get("user_intent") == "correction",
        "previous_query": query,
        "previous_answer": answer_content
    }

def direct_response_node(state: AgentState):
    """Handle greetings and general conversation."""
    query = state["messages"][-1].content
    intent = state.get("user_intent", "general_chat")
    
    if intent == "greeting":
        prompt = f"""
The user said: "{query}"

Respond warmly as a Hybris Developer AI Agent. Introduce yourself briefly and let them know you can help with:
- Generating FlexSearch queries
- Writing Groovy scripts for HAC
- Creating Impex data
- Answering Hybris/SAP Commerce questions

Keep it friendly and concise (2-3 sentences max).
"""
    else:
        prompt = f"""
You are a Hybris Developer AI Agent.
User: "{query}"

Respond naturally. If vague, ask clarifying questions about:
- Code generation (FlexSearch, Groovy, Impex)
- Technical explanation about Hybris
- Help with a specific Hybris feature

Keep it concise and helpful.
"""
    
    response = llm.invoke(prompt)
    return {"answer": response.content, "messages": [AIMessage(content=response.content)]}

def learner_node(state: AgentState):
    """Ask user if the general knowledge answer worked."""
    if not state.get("needs_learning", False):
        return {}
    
    learner_prompt = """

---

### 💡 Learner Agent

Since this answer was generated from general knowledge (not from our Knowledge Base), I'd like to learn from this interaction!

**Did this answer work for you?** 

If this answer solved your problem, I can save it to the Knowledge Base for future reference. Just reply with "yes", "worked", or "correct" and I'll add it automatically!

This helps improve future responses! ✨
"""
    
    # If it's a correction, customize the prompt
    intent = state.get("user_intent", "")
    
    # Check if the answer indicates confusion or request for clarification
    # If so, do NOT ask for learning confirmation
    failure_keywords = ["Please specify", "I don't understand", "could you clarify", "not sure which"]
    current_response = state.get("answer", "")
    if any(k.lower() in current_response.lower() for k in failure_keywords):
        return {"answer": current_response, "messages": [AIMessage(content=current_response)]}

    if intent == "correction":
        learner_prompt = """

---

### 💡 Learner Agent

I noticed you provided a correction or improvement! 🧠

**Would you like me to save this knowledge to the Knowledge Base?**

Reply "yes" or "save it" to confirm.
"""

    current_response = state.get("answer", "")
    updated_response = current_response + learner_prompt
    
    return {
        "answer": updated_response,
        "messages": [AIMessage(content=updated_response)],
        "learner_asked": True
    }

async def learner_save_node(state: AgentState):
    """Auto-save confirmed answer to KB."""
    previous_query = state.get("previous_query", "")
    previous_answer = state.get("previous_answer", "")
    
    if not previous_query or not previous_answer:
        return {"answer": "Sorry, I couldn't find the previous conversation to save."}
    
    # Clean the answer
    clean_answer = previous_answer
    
    # Remove Learn Agent prompt
    if "\n---\n" in clean_answer:
        clean_answer = clean_answer.split("\n---\n")[0].strip()
    elif "---" in clean_answer and "💡 Learner Agent" in clean_answer:
        clean_answer = clean_answer.split("---")[0].strip()
        
    # Use AI to intelligently clean the content (remove filler, extract code, etc.)
    clean_answer = await extractor.clean_kb_content(clean_answer)

    # Extract metadata using BOTH query and answer for context
    extraction_content = f"Query: {previous_query}\nAnswer: {clean_answer}"
    
    # But SAVE only the cleansed answer to keep the KB clean
    content = clean_answer
    
    try:
        metadata = await extractor.extract_metadata(extraction_content)
        
        # Use extracted summary as requested
        summary = metadata.summary
        
        doc_id = firebase_client.add_document({
            "title": metadata.title,
            "content": content,
            "tags": metadata.tags,
            "type": "text",
            "summary": summary,
            "status": "unverified",
            "ai_created": True,
            "created_at": datetime.now().isoformat()
        })
        
        save_response = f"""
✅ **Great! I've saved this to the Knowledge Base.**

**Document Details:**
- **ID:** {doc_id}
- **Title:** {metadata.title}
- **Tags:** {', '.join(metadata.tags)}
- **Status:** Unverified

[Source: {doc_id}]

**To edit or verify this document:**
1. Go to the **Knowledge Base** tab
2. Find the document (it will have a 🤖 "Added by AI" badge)
3. Click **Edit** to modify title, summary, tags, or content
4. Click **Verify** if the content is accurate

This will help improve future responses! 🎉
"""
        
        return {
            "answer": save_response,
            "messages": [AIMessage(content=save_response)],
            "source_ids": [doc_id],
            "learner_asked": False
        }
        
    except Exception as e:
        error_msg = f"Sorry, error while saving: {str(e)}\nYou can manually save using the AI Extractor tab."
        return {"answer": error_msg, "messages": [AIMessage(content=error_msg)], "learner_asked": False}

# --- Graph Construction ---

workflow = StateGraph(AgentState)

workflow.add_node("classifier", classify_intent_node)
workflow.add_node("retriever", retrieve_node)
workflow.add_node("generator", generate_node)
workflow.add_node("direct_response", direct_response_node)
workflow.add_node("learner", learner_node)
workflow.add_node("learner_save", learner_save_node)

def should_retrieve(state: AgentState):
    """Route based on intent."""
    intent = state.get("user_intent", "technical")
    if intent == "learner_confirmation":
        return "learner_save"
    elif intent == "technical":
        return "retriever"
    elif intent == "correction":
        # Modifications: Route correction to generator (to acknowledge) then learner
        return "generator"
    elif intent == "clarification":
        return "generator"
    else:
        return "direct_response"

workflow.set_entry_point("classifier")
workflow.add_conditional_edges(
    "classifier",
    should_retrieve,
    {
        "retriever": "retriever",
        "direct_response": "direct_response",
        "learner_save": "learner_save",
        "generator": "generator"
    }
)
workflow.add_edge("retriever", "generator")
workflow.add_edge("generator", "learner")
workflow.add_edge("learner", END)
workflow.add_edge("learner_save", END)
workflow.add_edge("direct_response", END)

# Add Persistence
memory = MemorySaver()
app = workflow.compile(checkpointer=memory)
