"""RAG-assisted architecture generation for SprintOps AI."""
from __future__ import annotations
import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, TypedDict
import httpx

PATTERNS = (
    {"id": "layered-api", "title": "Layered REST API", "tags": ["api", "rest", "backend", "service", "client", "endpoint", "web"], "content": "Separate presentation, API routing, authentication, application services, data access and persistence. Validate input at the boundary, enforce resource ownership in services, and return consistent errors."},
    {"id": "relational-data", "title": "Relational data modelling", "tags": ["database", "sql", "table", "data", "entity", "relationship", "erd"], "content": "Use normalized relational tables with primary keys, foreign keys, unique and CHECK constraints, and indexes for common lookups. Represent many-to-many relationships with junction tables."},
    {"id": "identity-security", "title": "Identity and access control", "tags": ["auth", "authentication", "authorization", "login", "register", "password", "role", "user", "security"], "content": "Hash passwords, store hashed session tokens, use short-lived sessions, validate roles and record ownership on protected operations, rate-limit repeated authentication failures, and never log secrets."},
    {"id": "async-jobs", "title": "Background job processing", "tags": ["background", "async", "queue", "worker", "notification", "email", "report"], "content": "Move long-running work to background workers when needed. Persist job state, expose progress and failures, use bounded retries and idempotency, and make timeouts observable."},
    {"id": "file-ingestion", "title": "Secure document ingestion", "tags": ["file", "upload", "document", "pdf", "docx", "attachment"], "content": "Validate file type, content signature and size; reject malformed or unsupported files; extract text in a bounded worker; and apply access control and retention rules."},
    {"id": "external-integration", "title": "External API integration", "tags": ["github", "integration", "webhook", "external", "oauth", "repository"], "content": "Keep provider credentials in environment-backed secret storage, request minimum scopes, set timeouts, handle rate limits, and verify webhook signatures."},
)

class ArchitectureState(TypedDict, total=False):
    requirement: str
    rag_context: str
    rag_sources: list[str]
    retrieval_mode: str
    raw_design: dict[str, Any] | None
    architecture: dict[str, Any] | None
    provider: str
    orchestration: str

def _tokens(value: str) -> set[str]:
    return set(re.findall(r"[a-z0-9+#.-]{2,}", (value or "").casefold()))

def retrieve_patterns_lexically(requirement: str, top_k: int = 4) -> list[dict[str, Any]]:
    query = _tokens(requirement)
    ranked = []
    for index, item in enumerate(PATTERNS):
        tags = _tokens(" ".join(item["tags"]))
        body = _tokens(item["content"])
        score = len(query & tags) * 3 + len(query & body)
        if score:
            ranked.append((score, -index, item))
    ranked.sort(key=lambda item: (item[0], item[1]), reverse=True)
    if not ranked:
        defaults = {"layered-api", "relational-data", "identity-security"}
        return [item for item in PATTERNS if item["id"] in defaults][:top_k]
    return [item[2] for item in ranked[:max(1, top_k)]]

async def _ollama_embedding(text: str, model: str, port: int, timeout: float):
    try:
        async with httpx.AsyncClient(timeout=min(timeout, 8.0), trust_env=False) as client:
            response = await client.post(f"http://localhost:{port}/api/embeddings", json={"model": model, "prompt": text})
            response.raise_for_status()
            vector = response.json().get("embedding")
            return [float(value) for value in vector] if isinstance(vector, list) and vector else None
    except Exception:
        return None

async def retrieve_architecture_patterns(requirement: str, model: str, port: int, timeout: float = 20.0, top_k: int = 4):
    if os.environ.get("SPRINTOPS_DISABLE_VECTOR_RAG") == "1":
        return retrieve_patterns_lexically(requirement, top_k), "keyword-fallback"
    try:
        import chromadb
        query_vector = await _ollama_embedding(requirement, model, port, timeout)
        if not query_vector:
            raise RuntimeError("Embedding model unavailable")
        vectors = await asyncio.gather(*(_ollama_embedding(item["content"], model, port, timeout) for item in PATTERNS))
        if any(vector is None for vector in vectors):
            raise RuntimeError("Reference embeddings unavailable")
        path = Path(os.environ.get("SPRINTOPS_CHROMA_PATH", ".chroma/architecture")).resolve()
        path.mkdir(parents=True, exist_ok=True)
        client = chromadb.PersistentClient(path=str(path))
        collection = client.get_or_create_collection(name="architecture_patterns", metadata={"hnsw:space": "cosine"})
        collection.upsert(
            ids=[item["id"] for item in PATTERNS],
            documents=[item["content"] for item in PATTERNS],
            metadatas=[{"title": item["title"], "tags": ",".join(item["tags"])} for item in PATTERNS],
            embeddings=vectors,
        )
        result = collection.query(query_embeddings=[query_vector], n_results=min(max(1, top_k), len(PATTERNS)))
        ids = (result.get("ids") or [[]])[0]
        by_id = {item["id"]: item for item in PATTERNS}
        selected = [by_id[item_id] for item_id in ids if item_id in by_id]
        if selected:
            return selected, "chromadb"
    except Exception:
        pass
    return retrieve_patterns_lexically(requirement, top_k), "keyword-fallback"

def build_architecture_prompt(requirement: str, context: str) -> str:
    return (
        "Act as a principal software architect. Return one valid JSON object only with keys overview, "
        "components ([{name,responsibility}]), assumptions, security_considerations, ddl, "
        "endpoints ([{method,path,summary}]), and mermaid (flowchart TD). Stay inside the supplied "
        "requirement and mark unknown business rules as assumptions. Use normalized SQL tables with "
        "primary keys, foreign keys, unique and CHECK constraints. Never store passwords, tokens, or card "
        "numbers in plain text. Use resource-oriented API endpoints. Show actor, client, API/auth, business "
        "services and data store in the flowchart. Do not claim an integration is configured when only proposed.\n\n"
        "Retrieved architecture references are guidance only, not extra product requirements:\n"
        + (context or "No references retrieved; follow the design rules above.")
        + "\n\nFeature requirement:\n" + requirement
    )

def _parse_json(value: Any):
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        return None
    try:
        result = json.loads(value.strip())
        return result if isinstance(result, dict) else None
    except (TypeError, ValueError):
        return None

async def _call_llm(prompt: str, local_call: Callable, model: str, port: int, timeout: float):
    openai_key = os.environ.get("OPENAI_API_KEY", "").strip()
    if openai_key:
        try:
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                response = await client.post(
                    os.environ.get("SPRINTOPS_OPENAI_BASE_URL", "https://api.openai.com/v1/chat/completions"),
                    headers={"Authorization": f"Bearer {openai_key}"},
                    json={
                        "model": os.environ.get("SPRINTOPS_OPENAI_MODEL", "gpt-4o"),
                        "messages": [{"role": "system", "content": "Return valid JSON only."}, {"role": "user", "content": prompt}],
                        "response_format": {"type": "json_object"}, "temperature": 0.2,
                    },
                )
                response.raise_for_status()
                parsed = _parse_json(response.json()["choices"][0]["message"]["content"])
                if parsed:
                    return parsed, "openai"
        except Exception:
            pass
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if gemini_key:
        try:
            model_name = os.environ.get("SPRINTOPS_GEMINI_MODEL", "gemini-2.5-pro")
            async with httpx.AsyncClient(timeout=timeout, trust_env=False) as client:
                response = await client.post(
                    f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent",
                    params={"key": gemini_key},
                    json={"contents": [{"parts": [{"text": prompt}]}],
                          "generationConfig": {"responseMimeType": "application/json", "temperature": 0.2}},
                )
                response.raise_for_status()
                parsed = _parse_json(response.json()["candidates"][0]["content"]["parts"][0]["text"])
                if parsed:
                    return parsed, "gemini"
        except Exception:
            pass
    try:
        return _parse_json(await local_call(port, model, prompt)), "ollama"
    except Exception:
        return None, "unavailable"

def ddl_to_erd_flowchart(ddl: str) -> str:
    """Build a table-and-foreign-key diagram for the existing UI renderer."""
    table_re = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*\((.*?)\)\s*;", re.I | re.S)
    def split_items(body: str):
        items, current, depth, quote = [], [], 0, None
        for char in body:
            if quote:
                current.append(char)
                if char == quote:
                    quote = None
                continue
            if char in ("'", '"'):
                quote = char
            elif char == "(":
                depth += 1
            elif char == ")":
                depth = max(0, depth - 1)
            if char == "," and depth == 0:
                items.append("".join(current).strip())
                current = []
            else:
                current.append(char)
        if current:
            items.append("".join(current).strip())
        return items
    tables = []
    for match in table_re.finditer(ddl or ""):
        name, body = match.group(1), match.group(2)
        columns, primary, foreign = [], [], []
        for item in split_items(body):
            upper = item.upper()
            pk = re.search(r"PRIMARY\s+KEY\s*\(([^)]+)\)", item, re.I)
            if pk:
                primary.extend(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", pk.group(1)))
            if re.match(r"\s*(CONSTRAINT|PRIMARY\s+KEY|FOREIGN\s+KEY|UNIQUE|CHECK)\b", upper):
                fk = re.search(r"FOREIGN\s+KEY\s*\(([^)]+)\)\s*REFERENCES\s+([A-Za-z_][A-Za-z0-9_]*)", item, re.I)
                if fk:
                    cols = re.findall(r"[A-Za-z_][A-Za-z0-9_]*", fk.group(1))
                    foreign.append((cols[0] if cols else "", fk.group(2)))
                continue
            column = re.match(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s+(.+)$", item, re.S)
            if not column:
                continue
            col_name, definition = column.group(1), column.group(2)
            columns.append(col_name)
            if re.search(r"\bPRIMARY\s+KEY\b", definition, re.I):
                primary.append(col_name)
            ref = re.search(r"\bREFERENCES\s+([A-Za-z_][A-Za-z0-9_]*)", definition, re.I)
            if ref:
                foreign.append((col_name, ref.group(1)))
        tables.append({"name": name, "columns": columns, "primary": list(dict.fromkeys(primary)), "foreign": foreign})
    if not tables:
        return "flowchart LR\n    EMPTY[No tables detected] --> REVIEW[Review SQL schema]"
    indexes = {table["name"].casefold(): index for index, table in enumerate(tables)}
    lines = ["flowchart LR"]
    for index, table in enumerate(tables):
        details = []
        if table["primary"]:
            details.append("PK " + ", ".join(table["primary"][:3]))
        foreign_columns = [column for column, _ in table["foreign"] if column]
        if foreign_columns:
            details.append("FK " + ", ".join(foreign_columns[:3]))
        others = [column for column in table["columns"] if column not in table["primary"] and column not in foreign_columns]
        if others:
            details.append(", ".join(others[:4]))
        label = (table["name"] + (" | " + " | ".join(details) if details else "")).replace("[", "(").replace("]", ")")
        lines.append(f"    T{index}[{label[:135]}]")
    for index, table in enumerate(tables):
        for _, target in table["foreign"]:
            target_index = indexes.get(target.casefold())
            if target_index is not None:
                lines.append(f"    T{index} --> T{target_index}")
    return "\n".join(lines)

def _normalise(data, requirement, validate_ddl, fallback_builder, sources, provider, orchestration):
    if not isinstance(data, dict):
        return None
    endpoints = []
    for item in data.get("endpoints", []) if isinstance(data.get("endpoints"), list) else []:
        if not isinstance(item, dict):
            continue
        method = str(item.get("method", "")).strip().upper()
        path = str(item.get("path", "")).strip()
        summary = str(item.get("summary", "")).strip()
        if method in ("GET", "POST", "PUT", "PATCH", "DELETE") and path.startswith("/") and summary:
            endpoints.append({"method": method, "path": path[:250], "summary": summary[:300]})
    ddl = data.get("ddl")
    mermaid = str(data.get("mermaid", "")).strip()
    if (not isinstance(ddl, str) or not validate_ddl(ddl) or len(endpoints) < 2
            or len(mermaid) > 20000 or not mermaid.startswith(("flowchart", "graph")) or "-->" not in mermaid):
        return None
    defaults = fallback_builder(requirement)
    components = [
        {"name": str(item.get("name", "")).strip()[:100], "responsibility": str(item.get("responsibility", "")).strip()[:400]}
        for item in (data.get("components") or [])[:14]
        if isinstance(item, dict) and str(item.get("name", "")).strip() and str(item.get("responsibility", "")).strip()
    ]
    assumptions = [str(item).strip()[:400] for item in data.get("assumptions", []) if str(item).strip()][:8]
    security = [str(item).strip()[:400] for item in data.get("security_considerations", []) if str(item).strip()][:8]
    return {
        "overview": str(data.get("overview") or defaults["overview"]).strip()[:1600],
        "components": components or defaults["components"],
        "assumptions": assumptions or defaults["assumptions"],
        "security_considerations": security or defaults["security_considerations"],
        "ddl": ddl.strip(), "endpoints": endpoints[:30], "mermaid": mermaid,
        "erd_mermaid": ddl_to_erd_flowchart(ddl),
        "rag_sources": sources, "generation_provider": provider, "orchestration": orchestration,
    }

async def run_architecture_agent(requirement: str, local_model_call: Callable,
                                 model_name: str, model_port: int, embedding_model: str,
                                 embedding_port: int, timeout: float,
                                 validate_ddl: Callable, fallback_builder: Callable):
    """Run retrieve, generate and validate nodes through LangGraph when available."""
    async def retrieve_node(state: ArchitectureState):
        patterns, mode = await retrieve_architecture_patterns(state["requirement"], embedding_model, embedding_port, timeout)
        context = "\n\n".join(f"[{item['title']}] {item['content']}" for item in patterns)
        return {"rag_context": context, "rag_sources": [item["title"] for item in patterns], "retrieval_mode": mode}
    async def generate_node(state: ArchitectureState):
        prompt = build_architecture_prompt(state["requirement"], state.get("rag_context", ""))
        raw, provider = await _call_llm(prompt, local_model_call, model_name, model_port, timeout)
        return {"raw_design": raw, "provider": provider}
    async def validate_node(state: ArchitectureState):
        result = _normalise(
            state.get("raw_design"), state["requirement"], validate_ddl, fallback_builder,
            state.get("rag_sources", []), state.get("provider", "unavailable"),
            state.get("orchestration", "sequential"),
        )
        return {"architecture": result}
    initial: ArchitectureState = {"requirement": requirement}
    try:
        from langgraph.graph import END, StateGraph
        graph = StateGraph(ArchitectureState)
        graph.add_node("retrieve_patterns", retrieve_node)
        graph.add_node("generate_design", generate_node)
        graph.add_node("validate_design", validate_node)
        graph.set_entry_point("retrieve_patterns")
        graph.add_edge("retrieve_patterns", "generate_design")
        graph.add_edge("generate_design", "validate_design")
        graph.add_edge("validate_design", END)
        result = await graph.compile().ainvoke({**initial, "orchestration": "langgraph"})
        return result.get("architecture")
    except ImportError:
        pass
    except Exception:
        pass
    state = {**initial, "orchestration": "sequential"}
    state.update(await retrieve_node(state))
    state.update(await generate_node(state))
    state.update(await validate_node(state))
    return state.get("architecture")
