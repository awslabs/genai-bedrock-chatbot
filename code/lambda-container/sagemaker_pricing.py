import logging
from llama_index.core import Settings
from llama_index.core import SQLDatabase, VectorStoreIndex
from llama_index.core.objects import (
    SQLTableNodeMapping,
    ObjectIndex,
    SQLTableSchema,
)
from llama_index.llms.bedrock_converse import BedrockConverse
from llama_index.core.prompts import PromptTemplate
from llama_index.core.indices.struct_store import SQLTableRetrieverQueryEngine
from llama_index.embeddings.langchain import LangchainEmbedding
from langchain_aws import BedrockEmbeddings
from sqlalchemy import create_engine
from prompt_templates import SQL_TEMPLATE_STR, RESPONSE_TEMPLATE_STR
from connections import Connections


table_details = {
    "real_time_inference_price": "real time inference instance price data, includes instance name, price, memory.Use this as default table if non specified",
    "training_price": "training instance price data, includes instance name, price, memory.",
    "asynchronous_inference_price": "asynchronous inference instance price data, includes instance name, price, memory",
    "inference_accelerator_price": "inference accelerator instance price data, includes instance name, price, memory",
}


SQL_PROMPT = PromptTemplate(SQL_TEMPLATE_STR)
RESPONSE_PROMPT = PromptTemplate(RESPONSE_TEMPLATE_STR)


def create_sql_engine():
    """
    Connect to Amazon Athena
    """
    s3_staging_dir = f"{Connections.s3_pricing_bucket_name}/athena-results/"
    region = Connections.region_name
    database = Connections.sagemaker_pricing_database
    conn_url = f"awsathena+rest://athena.{region}.amazonaws.com/{database}?s3_staging_dir=s3://{s3_staging_dir}"
    engine = create_engine(conn_url)
    return engine


def create_query_engine(SQL_PROMPT=SQL_PROMPT, RESPONSE_PROMPT=RESPONSE_PROMPT):
    """
    Create query engine
    """
    engine = create_sql_engine()
    sql_database = SQLDatabase(engine, sample_rows_in_table_info=2)

    # Use the same Bedrock model mapping as the rest of the app, via the
    # Converse API (supports current Claude models and global inference profiles).
    pricing_model_id = Connections.MODELID_MAPPING["ClaudeSonnet"]
    llm_kwargs = {}
    if Connections.supports_sampling_params(pricing_model_id):
        llm_kwargs["temperature"] = 0
    llm = BedrockConverse(
        model=pricing_model_id,
        client=Connections.bedrock_client,
        **llm_kwargs,
    )
    # Wrapped through LangChain's Bedrock embeddings so any Bedrock embedding
    # model ID can be used (the llama-index Bedrock embedding integration only
    # accepts a fixed allowlist of model IDs).
    embeddings = LangchainEmbedding(
        BedrockEmbeddings(
            client=Connections.bedrock_client,
            model_id="cohere.embed-v4:0",
        )
    )

    Settings.llm = llm
    Settings.embed_model = embeddings

    table_node_mapping = SQLTableNodeMapping(sql_database)
    table_schema_objs = []
    tables = list(sql_database._all_tables)
    for table in tables:
        table_schema_objs.append(
            (SQLTableSchema(table_name=table, context_str=table_details[table]))
        )

    obj_index = ObjectIndex.from_objects(
        table_schema_objs,
        table_node_mapping,
        VectorStoreIndex,
    )

    query_engine = SQLTableRetrieverQueryEngine(
        sql_database,
        obj_index.as_retriever(similarity_top_k=5),
        text_to_sql_prompt=SQL_PROMPT,
        response_synthesis_prompt=RESPONSE_PROMPT,
    )
    prompts_dict = query_engine.get_prompts()
    logging.debug("prompts_dict: %s", prompts_dict)
    return query_engine, obj_index


query_engine, obj_index = create_query_engine()
