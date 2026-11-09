# Architecture Agent setup

The Spec-to-Architecture agent retrieves relevant design patterns, generates a design with an LLM, and validates the result. It uses LangGraph and ChromaDB when installed; otherwise it falls back to sequential orchestration and keyword retrieval.

## Optional AI dependencies

Install the optional vector-store and graph packages:

~~~bash
pip install -r requirements-ai.txt
~~~

## LLM provider configuration

Set one provider key in the environment (never commit keys to Git):

- OPENAI_API_KEY with optional SPRINTOPS_OPENAI_MODEL (default: gpt-4o).
- GEMINI_API_KEY with optional SPRINTOPS_GEMINI_MODEL (default: gemini-2.5-pro).

When neither hosted provider is configured or a provider request fails, the agent uses the existing local Ollama architecture model. Configure it with SPRINTOPS_ARCH_MODEL and SPRINTOPS_ARCH_PORT.

## RAG configuration

ChromaDB stores curated architecture patterns under .chroma/architecture by default. Set SPRINTOPS_CHROMA_PATH to change the location. Pattern embeddings use the existing local Ollama embedding service configured by SPRINTOPS_EMBED_MODEL and SPRINTOPS_EMBED_PORT. If ChromaDB or the embedding service is unavailable, the agent uses its dependency-free keyword retriever.

The generated architecture includes a Mermaid-compatible table relationship diagram derived from the validated SQL schema, in addition to the architecture flowchart and API contract.
