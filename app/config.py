import os
from dotenv import load_dotenv

load_dotenv()


def get_databricks_config():

    config = {
        "server_hostname": os.getenv("DATABRICKS_SERVER_HOSTNAME"),
        "http_path": os.getenv("DATABRICKS_HTTP_PATH"),
        "access_token": os.getenv("DATABRICKS_TOKEN"),
    }

    missing = [key for key, value in config.items() if not value]

    if missing:
        raise ValueError(f"Missing Databricks configuration: {missing}")

    return config
