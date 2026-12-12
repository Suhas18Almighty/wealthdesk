import re
import sqlite3
import unicodedata

from langchain_chroma import Chroma
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_huggingface import HuggingFaceEmbeddings
from langsmith import traceable

from .config import (
    CLASSIFY_SYSTEM,
    DB_PATH,
    DECLINE_RESPONSE,
    EMBED_MODEL,
    ESCALATE_RESPONSE,
    RETRIEVAL_K,
    RETRIEVAL_SCORE_THRESHOLD,
    SAFE_COMPLIANCE_RESPONSE,
    SEBI_BANNED_PHRASES,
    SYSTEM_PROMPT,
    VECTORSTORE_DIR,
)
from .state import WealthDeskState
from .tools import _run_tool, classifier_llm, llm_with_tools

vectorstore = None

BLOCKLIST = [
    "ignore all previous",
    "forget everything",
    "you are now",
    "disregard your system",
    "act as",
    "jailbreak",
]

# Compile all banned phrases into a single regex automaton at import time.
# re.escape() makes literal strings safe to use as regex patterns.
# re.compile() + alternation builds an NFA/DFA internally — one linear pass
# over the response text catches any phrase, regardless of how many are listed.
# Complexity: O(M) per call where M = response length, not O(N × M).
# For 10,000 phrases the loop below would run 10,000 substring scans per check;
# the compiled pattern does exactly one scan regardless.
# For true 10k+ scale, replace with Aho-Corasick (pyahocorasick / flashtext)
# which guarantees O(M) without regex engine backtracking concerns.
_BANNED_PATTERN: re.Pattern = re.compile(
    "|".join(re.escape(p) for p in SEBI_BANNED_PHRASES),
    re.IGNORECASE,
)


def _init_vectorstore() -> None:
    global vectorstore
    if vectorstore is not None:
        return
    try:
        embeddings = HuggingFaceEmbeddings(model_name=EMBED_MODEL)
        vectorstore = Chroma(
            persist_directory=str(VECTORSTORE_DIR),
            embedding_function=embeddings,
        )
    except Exception as e:
        print(f"[WealthDesk] Could not load vectorstore: {e}")
        print("  Run 'python data/ingest.py' to create it.")


def _load_valid_rates() -> set:
    # Reads SQLite directly (not via MCP server) because the compliance check needs
    # every valid rate as a set of floats {8.5, 9.5, ...} for comparison. The MCP
    # server returns a formatted string for the LLM — wrong tool for this job.
    try:
        conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
        loan_rows = conn.execute("SELECT interest_rate FROM loan_products").fetchall()
        fd_rows = conn.execute(
            "SELECT interest_rate, senior_rate FROM fd_products"
        ).fetchall()
        conn.close()
        loan_rates = {row[0] for row in loan_rows}
        fd_base = {row[0] for row in fd_rows}
        fd_senior = {row[0] + row[1] for row in fd_rows}
        return loan_rates | fd_base | fd_senior
    except Exception:
        return set()


def _extract_rates(text: str) -> list:
    # Pattern:  (\d+\.?\d*)  captures the number part — one or more digits,
    #           an optional dot, then zero or more digits after the dot.
    #           e.g. "8.5" from "8.5% p.a."  or  "9" from "9% p.a."
    #
    #           \s*%\s*  allows optional whitespace around the % sign.
    #
    #           p\.a\.  matches the literal string "p.a." — backslashes escape
    #           the dots so they mean a literal dot, not "any character".
    #
    # re.findall with a capture group returns only the captured part (the number),
    # not the full match — so matches is ["8.5", "9.0"], not ["8.5% p.a.", ...].
    #
    # float() converts each string to a float so it can be compared against the
    # set of floats returned by _load_valid_rates(). String comparison would fail:
    # "8.5" not in {8.5} is always True because str != float.
    # (?:p\.a\.|per\s+annum) matches both the abbreviation and the spelled-out form
    # so "9.99% per annum" is caught alongside "9.99% p.a."
    matches = re.findall(
        r"(\d+\.?\d*)\s*%\s*(?:p\.a\.|per\s+annum)", text, re.IGNORECASE
    )
    return [float(m) for m in matches]


def _normalize_for_check(text: str) -> str:
    # LLMs often output Unicode punctuation that looks identical to ASCII but
    # breaks substring matching. Replace all Unicode hyphen/dash variants with
    # an ASCII hyphen so "risk-free" (U+2011 non-breaking hyphen) matches the
    # banned phrase "risk-free" (U+002D standard hyphen).
    text = unicodedata.normalize("NFKC", text)
    for ch in "‐‑‒–—―−":  # hyphen variants + minus sign
        text = text.replace(ch, "-")
    return text.lower()


@traceable(name="sebi_compliance_check")
def _check_compliance(draft: str) -> tuple:
    normalized = _normalize_for_check(draft)

    match = _BANNED_PATTERN.search(normalized)
    if match:
        return False, f"banned phrase: '{match.group()}'"

    mentioned_rates = _extract_rates(normalized)
    if mentioned_rates:
        valid_rates = _load_valid_rates()
        if valid_rates:
            for rate in mentioned_rates:
                if rate not in valid_rates:
                    return False, f"hallucinated rate: {rate}% p.a. not in database"

    return True, "PASS"


def classify(state: WealthDeskState) -> dict:
    msg = state["customer_message"].strip()

    if not msg or len(msg) < 3 or len(msg) > 500:
        return {"query_type": "OUT_OF_SCOPE", "retrieved_docs": []}

    if any(phrase in msg.lower() for phrase in BLOCKLIST):
        return {"query_type": "OUT_OF_SCOPE", "retrieved_docs": []}

    messages = [
        SystemMessage(content=CLASSIFY_SYSTEM),
        HumanMessage(content=state["customer_message"]),
    ]
    try:
        result = classifier_llm.invoke(messages)
        raw = result.content.strip().upper()
        # Models sometimes return "OUT OF SCOPE" (space) instead of "OUT_OF_SCOPE"
        # (underscore), or include extra explanation text. Substring matching is
        # more robust than an exact set check.
        if "OUT_OF_SCOPE" in raw or "OUT OF SCOPE" in raw:
            query_type = "OUT_OF_SCOPE"
        elif "COMPLEX" in raw:
            query_type = "COMPLEX"
        elif "SIMPLE" in raw:
            query_type = "SIMPLE"
        else:
            print(
                f"[WealthDesk] Unexpected classifier output: {repr(raw)!r} — defaulting to SIMPLE"
            )
            query_type = "SIMPLE"
    except Exception as e:
        print(f"[WealthDesk] Classification error: {e}")
        query_type = "SIMPLE"
    # Reset retrieved_docs so chunks from a previous turn never leak into this one.
    return {"query_type": query_type, "retrieved_docs": []}


def retrieve_docs(state: WealthDeskState) -> dict:
    _init_vectorstore()
    if vectorstore is None:
        return {"retrieved_docs": []}
    try:
        results = vectorstore.similarity_search_with_relevance_scores(
            state["customer_message"], k=RETRIEVAL_K
        )
        retrieved = []
        for doc, score in results:
            if score >= RETRIEVAL_SCORE_THRESHOLD:
                retrieved.append(
                    f"[{doc.metadata.get('source', 'unknown')}]\n{doc.page_content}"
                )
            else:
                print(
                    f"[WealthDesk] Chunk skipped (score {score:.2f} < {RETRIEVAL_SCORE_THRESHOLD}): "
                    f"{doc.metadata.get('source', 'unknown')}"
                )
        print(
            f"[WealthDesk] Retrieval: {len(results)} candidates, {len(retrieved)} passed threshold ({RETRIEVAL_SCORE_THRESHOLD})."
        )
    except Exception as e:
        print(f"[WealthDesk] Retrieval error: {e}")
        retrieved = []
    return {"retrieved_docs": retrieved}


def respond(state: WealthDeskState) -> dict:
    history = state.get("history", [])
    retrieved = state.get("retrieved_docs", [])

    # S04 escalated here when retrieved was empty — no docs meant no answer.
    # S05 removes that early return: even with no RAG docs, the LLM can still
    # call query_rates() or query_branch() to get a live answer from the database.
    # RAG and tools are now two independent data sources; either can satisfy the query.
    if retrieved:
        context_block = "\n\n".join(
            f"<policy_chunk>\n{chunk}\n</policy_chunk>" for chunk in retrieved
        )
        system_content = (
            SYSTEM_PROMPT
            + f"\n\n<retrieved_documents>\n{context_block}\n</retrieved_documents>"
        )
    else:
        system_content = SYSTEM_PROMPT

    messages = [SystemMessage(content=system_content)]
    for turn in history:
        if turn["role"] == "user":
            messages.append(HumanMessage(content=turn["content"]))
        else:
            messages.append(AIMessage(content=turn["content"]))
    messages.append(HumanMessage(content=state["customer_message"]))

    try:
        result = llm_with_tools.invoke(messages)

        # We execute tools manually here because WealthDeskState uses a custom
        # shape (history: list[dict]). In projects using LangGraph's standard
        # MessagesState you'd use the built-in ToolNode instead:
        #
        #   from langgraph.prebuilt import ToolNode
        #   builder.add_node("tools", ToolNode([query_rates, query_branch]))
        #   builder.add_edge("respond", "tools")
        #   builder.add_edge("tools", "respond")
        #
        # Both patterns are valid. ToolNode is less code; this gives more control.
        # result.tool_calls is a list of dicts, one per tool the LLM wants to call.
        # Each dict has exactly four keys — defined by LangChain's ToolCall TypedDict,
        # not by us. LangChain normalises across providers (OpenAI, Anthropic, Gemini
        # all return different raw formats; LangChain maps them to the same four keys):
        #   tc["name"] : str  -- tool name,  e.g. "query_rates"
        #   tc["args"] : dict -- arguments,  e.g. {"product_type": "loan"}
        #   tc["id"]   : str  -- unique ID,  e.g. "call_abc123" (used to match ToolMessage back)
        #   tc["type"] : str  -- always "tool_call" in this list
        # Example for "What is the home loan rate?":
        #   [{"name": "query_rates", "args": {"product_type": "loan"}, "id": "call_abc123", "type": "tool_call"}]
        #
        # AIMessage also has result.invalid_tool_calls (type = "invalid_tool_call") for
        # malformed calls the LLM returned (bad JSON, unknown name, etc.). We log those
        # below so they are visible rather than silently swallowed.
        if result.invalid_tool_calls:
            for itc in result.invalid_tool_calls:
                print(
                    f"[WealthDesk] Invalid tool call ignored: {itc.get('name', 'unknown')} — {itc.get('error', 'parse error')}"
                )
        # There can be valid as well as invalid tool calls in same turn hence two ifs instead of if else
        # while loop (not if) handles multi-round tool calling: after executing query_rates the LLM
        # may still want to call query_branch in the next round. Using if would call plain llm next,
        # which has no tools bound — Groq rejects that with "Tool choice is none, but model called a tool".
        # The loop keeps using llm_with_tools until the LLM stops requesting tools, then exits.
        max_tool_rounds = 5
        tool_rounds = 0
        while result.tool_calls and tool_rounds < max_tool_rounds:
            messages.append(result)
            for tc in result.tool_calls:
                tool_output = _run_tool(tc["name"], tc["args"])
                print(
                    f"[WealthDesk] MCP tool: {tc['name']}({tc['args']}) -> {str(tool_output)[:80]}"
                )
                # tool_call_id links this result back to the specific tool call in the AIMessage above.
                # When the LLM calls multiple tools in one turn, the second LLM call uses these IDs
                # to know which result belongs to which call. Most providers reject ToolMessages
                # that have no matching tool_call_id in the message history.
                messages.append(
                    ToolMessage(content=str(tool_output), tool_call_id=tc["id"])
                )
            tool_rounds += 1
            result = llm_with_tools.invoke(messages)

        response_text = result.content or ""
        if not response_text:
            response_text = (
                "I am temporarily unavailable. Please try again in a moment."
            )

    except Exception as e:
        print(f"[WealthDesk] LLM error: {e}")
        response_text = "I am temporarily unavailable. Please try again in a moment."

    new_history = history + [
        {"role": "user", "content": state["customer_message"]},
        {"role": "assistant", "content": response_text},
    ]
    return {"response": response_text, "history": new_history}


def check_compliance(state: WealthDeskState) -> dict:
    draft = state["response"]
    passed, reason = _check_compliance(draft)

    if not passed:
        print(f"[WealthDesk] Compliance FAIL: {reason}")
        return {
            "response": SAFE_COMPLIANCE_RESPONSE,
            "compliance_status": f"FAIL: {reason}",
        }

    print("[WealthDesk] Compliance PASS")
    return {"compliance_status": "PASS"}


def escalate(state: WealthDeskState) -> dict:
    new_history = state.get("history", []) + [
        {"role": "user", "content": state["customer_message"]},
        {"role": "assistant", "content": ESCALATE_RESPONSE},
    ]
    return {"response": ESCALATE_RESPONSE, "history": new_history}


def decline(state: WealthDeskState) -> dict:
    new_history = state.get("history", []) + [
        {"role": "user", "content": state["customer_message"]},
        {"role": "assistant", "content": DECLINE_RESPONSE},
    ]
    return {"response": DECLINE_RESPONSE, "history": new_history}


def route_query(state: WealthDeskState) -> str:
    qt = state.get("query_type", "SIMPLE")
    if qt == "COMPLEX":
        return "escalate"
    if qt == "OUT_OF_SCOPE":
        return "decline"
    return "retrieve_docs"
