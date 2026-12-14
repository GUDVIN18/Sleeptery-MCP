from pydantic_settings import BaseSettings, SettingsConfigDict
from pydantic import Field


class Config(BaseSettings):
    DOCKER_SECRET: str = Field(validation_alias='DOCKER_SECRET')
    LOG_LEVEL: str = Field(validation_alias='LOG_LEVEL')
    MCP_API_TOKEN: str = Field(validation_alias='MCP_API_TOKEN')

    # URLS
    ST_SLEEP_URL: str = Field(validation_alias='ST_SLEEP_URL')
    ST_DIARY_URL: str = Field(validation_alias='ST_DIARY_URL')
    ST_ACCOUNT_MANAGER_URL: str = Field(validation_alias='ST_ACCOUNT_MANAGER_URL')

    QWEN_API_KEY: str | None = Field(None, validation_alias='QWEN_API_KEY')
    MODEL_SLEEP_AI: str | None = Field(None, validation_alias='MODEL_SLEEP_AI')
    MCP_URL: str | None = Field(None, validation_alias='MCP_URL')
    DB_AI_URL: str | None = Field(
        None,
        description="URL PostgreSQL для инструментов ИИ",
        validation_alias='DB_AI_URL',
    )
    DB_ST_SUPPORT_URL: str | None = Field(
        None,
        description="URL PostgreSQL для инструментов поддержки",
        validation_alias='DB_ST_SUPPORT_URL',
    )
    PROD_IP: str = Field(..., validation_alias='PROD_IP')
    SSH_KEY_PATH: str = Field(..., validation_alias='SSH_KEY_PATH')
    

    model_config = SettingsConfigDict(env_file='.env', env_file_encoding='utf-8', extra='ignore')

config = Config()
