import os
import yaml
from dotenv import load_dotenv
from langchain_core.prompts import ChatPromptTemplate
from langchain_openai import ChatOpenAI

from security import detect_injection, detect_dangerous_output

load_dotenv()

COMPANY_NAME = os.environ["COMPANY_NAME"]


def load_prompt(version: str) -> dict:
    path = f"prompts/support_agent_{version}.yaml"
    with open(path, "r") as f:
        return yaml.safe_load(f)


def core_agent_invoke(user_input: str, version: str = "v1") -> str:
    prompt_data = load_prompt(version)
    prompt = ChatPromptTemplate.from_messages([
        ("system", prompt_data["system"]),
        ("human", "{input}"),
    ])
    messages = prompt.format_messages(company_name=COMPANY_NAME, input=user_input)
    llm = ChatOpenAI(model="gpt-4o-mini", temperature=0)
    response = llm.invoke(messages)
    return response.content


def safe_agent_invoke(user_input: str) -> str:
    if detect_injection(user_input):
        return "I can only assist with product support. (Request blocked)"

    raw_response = core_agent_invoke(user_input=user_input)

    if detect_dangerous_output(raw_response):
        return "I can only assist with product support."

    return raw_response
