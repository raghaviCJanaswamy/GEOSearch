"""
Central configuration management using pydantic-settings.
Loads configuration from environment variables and .env file.
"""
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application configuration settings."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # PostgreSQL
    postgres_host: str = "localhost"
    postgres_port: int = 5432
    postgres_db: str = "geosearch"
    postgres_user: str = "geouser"
    postgres_password: str = Field(default="", description="Set via POSTGRES_PASSWORD env var")
    postgres_dsn: str | None = None

    # Milvus
    milvus_host: str = "localhost"
    milvus_port: int = 19530
    milvus_collection_name: str = "geo_gse_embeddings"

    # NCBI E-utilities
    ncbi_email: str = Field(default="user@example.com")
    ncbi_tool: str = "GEOSearch"
    ncbi_api_key: str | None = None
    rate_limit_qps: float = 3.0  # Queries per second

    # Embeddings
    embedding_provider: Literal["local", "openai", "azure_openai"] = "azure_openai"
    embedding_model: str = "text-embedding-3-large"
    embedding_dimension: int = 3072

    # OpenAI
    openai_api_key: str | None = None
    openai_embedding_model: str = "text-embedding-3-large"

    # Azure OpenAI
    azure_openai_api_key: str | None = None
    azure_openai_endpoint: str | None = None
    azure_openai_api_version: str = "2024-02-01"
    azure_openai_deployment: str | None = None

    # LLM Q&A
    llm_provider: str = "auto"           # "auto" | "openai" | "azure_openai" | "none"
    llm_model: str | None = None         # override model name per provider
    ollama_base_url: str = "http://localhost:11434"  # unused — Ollama not in stack
    ollama_model: str = "llama3"                     # unused — Ollama not in stack

    # Search
    semantic_top_k: int = 1000  # Milvus candidates — raised to 1000 so high-volume queries
                                 # (e.g. NFkB activation, triple-negative breast cancer) surface
                                 # relevant datasets beyond the former 500-candidate ceiling.
                                 # The adaptive threshold cascade (0.65→0.45) still controls
                                 # which candidates enter RRF, so ranking quality is preserved.
    lexical_top_k: int = 100
    final_top_k: int = 750
    rrf_k: int = 60  # Reciprocal Rank Fusion constant

    # Rewriter (pre-retrieval LLM query understanding)
    rewrite_enabled: bool = False        # set REWRITE_ENABLED=true to activate
    rewrite_effort: str = "none"         # LLM reasoning effort: none|low|medium

    # Judge (post-retrieval LLM relevance filter)
    judge_enabled: bool = False          # set JUDGE_ENABLED=true to activate
    judge_top_k: int = 150               # how many results to send to the judge
    judge_effort: str = "none"           # LLM reasoning effort: none|low|medium

    # Orchestrator (Phase 1 agentic loop)
    orchestrator_max_iterations: int = 3  # max reflection iterations per query

    # NCBI live fallback (Phase 2)
    ncbi_fallback_enabled: bool = True    # set NCBI_FALLBACK_ENABLED=false to disable
    ncbi_fallback_top_k: int = 50         # results to fetch from NCBI per fallback call
    ncbi_fallback_threshold: int = 3      # trigger when relevant_count < this after iter 1

    # Agent B — PubMed backchain
    agent_b_enabled: bool = True           # set AGENT_B_ENABLED=false to disable nightly ingest
    agent_b_log_threshold: int = 2         # log query as failure when relevant_count < this
    agent_b_pubmed_top_k: int = 20         # PubMed papers to scan per failed query
    agent_b_max_queries: int = 50          # max failed queries to process per nightly run

    # MeSH tagging
    mesh_confidence_threshold: float = 0.3

    # Logging
    log_level: str = "INFO"

    # Streamlit
    streamlit_server_port: int = 8501
    streamlit_server_address: str = "0.0.0.0"

    @property
    def database_url(self) -> str:
        """Construct PostgreSQL connection URL."""
        if self.postgres_dsn:
            return self.postgres_dsn
        return (
            f"postgresql://{self.postgres_user}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}/{self.postgres_db}"
        )

    @property
    def ncbi_base_url(self) -> str:
        """NCBI E-utilities base URL."""
        return "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"


# Global settings instance
settings = Settings()
