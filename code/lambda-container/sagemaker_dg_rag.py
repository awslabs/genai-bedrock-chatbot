import logging
from operator import itemgetter
from langchain_core.prompts import ChatPromptTemplate, HumanMessagePromptTemplate
from langchain_core.runnables.history import RunnableWithMessageHistory
from langchain_core.output_parsers import StrOutputParser
from langchain_core.messages import SystemMessage
from connections import Connections
from utils import get_by_session_id
from prompt_templates import RAG_SYS, RAG_TEMPLATE


def doc_retrieval(query, K=5):
    """
    Answer user's query about Amazon SageMaker
    """
    response = Connections.bedrock_agent_runtime_client.retrieve(
        knowledgeBaseId=Connections.knowledge_base_id,
        retrievalQuery={"text": query},
        retrievalConfiguration={"managedSearchConfiguration": {"numberOfResults": K}},
    )
    results = response["retrievalResults"]

    titles_by_url = {}
    for result in results:
        url = result["location"]["webLocation"]["url"]
        title = result.get("metadata", {}).get("_document_title", url)
        titles_by_url.setdefault(url, " ".join(title.split()))
    refs_str = "".join(
        f"{i}. [{title}]({url})\n\n"
        for i, (url, title) in enumerate(titles_by_url.items(), start=1)
    )

    context = "\n\n".join(result["content"]["text"] for result in results)

    prompt = ChatPromptTemplate.from_messages(
        [
            SystemMessage(content=(RAG_SYS)),
            HumanMessagePromptTemplate.from_template(RAG_TEMPLATE),
        ]
    )
    llm = Connections.get_bedrock_llm(model_name="ClaudeSonnet", max_tokens=1024)
    rag_chain = (
        {
            "context": itemgetter("context"),
            "question": itemgetter("question"),
        }
        | prompt
        | llm
        | StrOutputParser()
    )

    rag_chain_with_memory = RunnableWithMessageHistory(
        rag_chain,
        get_by_session_id,
        input_messages_key="question",
        history_messages_key="history",
    )
    answer = rag_chain_with_memory.invoke(
        {"context": context, "question": query},
        config={"configurable": {"session_id": "1"}},
    )
    output = {"source": refs_str, "answer": answer}
    logging.debug(output)
    return output
