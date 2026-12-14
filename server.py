import asyncio
import os
import secrets
import time
from html import escape
from urllib.parse import parse_qs

from mcp.server import MCPServer
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    AuthorizeError,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    RegistrationError,
    TokenError,
    construct_redirect_uri,
)
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from redis.asyncio import Redis
from pydantic import TypeAdapter
from sqlalchemy.engine import make_url
from sshtunnel import SSHTunnelForwarder
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from app.include.config import config
from app.include.logging_config import logger as log
from app.integrations import StDiaryMCP, StPostgreSQLMCP, StSleepMCP, StSupportMCP


class OAuthProvider(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self):
        self.issuer_url = "https://mcp.sleeptery.ru"
        self.resource_url = f"{self.issuer_url}/mcp"
        self.scopes = ["mcp:access"]
        self.login_path = "/oauth/login"
        self.settings = AuthSettings(
            issuer_url=self.issuer_url,
            resource_server_url=self.resource_url,
            required_scopes=self.scopes,
            validate_token_resource=True,
            client_registration_options=ClientRegistrationOptions(
                enabled=True,
                valid_scopes=self.scopes,
                default_scopes=self.scopes,
            ),
        )

        self.redis = Redis.from_url(
            os.getenv("MCP_REDIS_URL", "redis://localhost:6379/0"),
            socket_connect_timeout=3, socket_timeout=5,
        )
        self.pending_codec = TypeAdapter(tuple[AuthorizationCode, str | None])

    async def _load(self, key, model):
        raw = await self.redis.get(key)
        return model.model_validate_json(raw) if raw else None

    def _matches_api_token(self, token: str) -> bool:
        api_token = config.MCP_API_TOKEN
        return bool(api_token) and secrets.compare_digest(token.encode(), api_token.encode())

    async def get_client(self, client_id: str):
        raw = await self.redis.hget("mcp:oauth:clients", client_id)
        return OAuthClientInformationFull.model_validate_json(raw) if raw else None

    async def register_client(self, client_info: OAuthClientInformationFull):
        for uri in client_info.redirect_uris or []:
            loopback = uri.scheme == "http" and uri.host in {"localhost", "127.0.0.1", "[::1]"}
            if (uri.scheme != "https" and not loopback) or uri.fragment or not uri.host:
                raise RegistrationError("invalid_redirect_uri", "Use HTTPS or a loopback HTTP URL")
        data = client_info.model_dump_json()
        if len(data) > 8192 or not await self.redis.eval("""
            if redis.call('HLEN', KEYS[1]) >= 1024 then return 0 end
            return redis.call('HSETNX', KEYS[1], ARGV[1], ARGV[2])
        """, 1, "mcp:oauth:clients", client_info.client_id, data):
            raise RegistrationError("invalid_client_metadata", "Client registration limit reached")

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams):
        if params.resource not in (None, self.resource_url):
            raise AuthorizeError("invalid_target", "Unknown MCP resource")

        now = time.time()
        login_id = secrets.token_urlsafe(32)
        pending = (
            AuthorizationCode(
                code=secrets.token_urlsafe(32),
                scopes=params.scopes or self.scopes,
                expires_at=now + 300,
                client_id=client.client_id,
                code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=self.resource_url,
            ),
            params.state,
        )
        if not await self.redis.eval("""
            redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', ARGV[1])
            if redis.call('ZCARD', KEYS[1]) >= 256 then return 0 end
            redis.call('ZADD', KEYS[1], ARGV[2], KEYS[2])
            redis.call('SET', KEYS[2], ARGV[3], 'EX', 300)
            return 1
        """, 2, "mcp:oauth:pending-index", f"mcp:oauth:pending:{login_id}",
            now, now + 300, self.pending_codec.dump_json(pending)):
            raise AuthorizeError("temporarily_unavailable", "Too many pending logins")
        return f"{self.issuer_url}{self.login_path}/{login_id}"

    async def load_authorization_code(self, client: OAuthClientInformationFull, authorization_code: str):
        return await self._load(f"mcp:oauth:code:{authorization_code}", AuthorizationCode)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode,
    ) -> OAuthToken:
        return await self._issue_tokens(client, authorization_code.scopes,
                                        f"mcp:oauth:code:{authorization_code.code}")

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        return await self._load(f"mcp:oauth:refresh:{refresh_token}", RefreshToken)

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str],
    ) -> OAuthToken:
        return await self._issue_tokens(client, scopes, f"mcp:oauth:refresh:{refresh_token.token}")

    async def _issue_tokens(self, client, scopes, grant_key: str) -> OAuthToken:
        now = int(time.time())
        access = secrets.token_urlsafe(32)
        refresh = None
        access_lifetime = 3600
        access_data = AccessToken(
            token=access, client_id=client.client_id, scopes=scopes,
            expires_at=now + access_lifetime, resource=self.resource_url,
        )
        if "refresh_token" in client.grant_types:
            refresh = secrets.token_urlsafe(32)
            refresh_data = RefreshToken(
                token=refresh, client_id=client.client_id, scopes=scopes, expires_at=now + 30 * 86400,
                resource=self.resource_url,
            )
        # Consume and replace a grant in one Redis operation across workers.
        if not await self.redis.eval("""
            local raw = redis.call('GET', KEYS[1])
            if not raw or cjson.decode(raw).client_id ~= ARGV[1] then return 0 end
            redis.call('DEL', KEYS[1])
            redis.call('SET', KEYS[2], ARGV[2], 'EX', ARGV[3])
            if #KEYS == 3 then
                redis.call('SET', KEYS[3], ARGV[4], 'EX', ARGV[5])
            end
            return 1
        """, 3 if refresh else 2, grant_key, f"mcp:oauth:access:{access}",
            *([f"mcp:oauth:refresh:{refresh}"] if refresh else []),
            client.client_id, access_data.model_dump_json(), access_lifetime,
            refresh_data.model_dump_json() if refresh else "", 30 * 86400):
            raise TokenError("invalid_grant")
        return OAuthToken(
            access_token=access, refresh_token=refresh, expires_in=access_lifetime, scope=" ".join(scopes),
        )

    async def load_access_token(self, token: str):
        if self._matches_api_token(token):
            return AccessToken(
                token=token, client_id="sleeptery", scopes=self.scopes, resource=self.resource_url,
            )
        return await self._load(f"mcp:oauth:access:{token}", AccessToken)

    async def login(self, request: Request) -> Response:
        headers = {
            "Cache-Control": "no-store",
            "Referrer-Policy": "same-origin",
            "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'",
        }
        login_id = request.path_params["login_id"]
        key = f"mcp:oauth:pending:{login_id}"
        raw = await self.redis.get(key)
        pending = self.pending_codec.validate_json(raw) if raw else None
        if pending is None or pending[0].expires_at <= time.time():
            return HTMLResponse("Срок запроса истёк. Начните вход заново.", status_code=400, headers=headers)

        code, state = pending
        message = ""
        if request.method == "POST":
            if request.headers.get("origin") != self.issuer_url:
                return Response(status_code=403, headers=headers)
            body = bytearray()
            async for chunk in request.stream():
                if len(body) + len(chunk) > 8192:
                    return Response(status_code=413, headers=headers)
                body.extend(chunk)
            fields = parse_qs(body.decode("ascii", errors="replace"))
            if self._matches_api_token(fields.get("token", [""])[0]):
                now = time.time()
                if code.expires_at <= now:
                    return Response(status_code=400, headers=headers)
                code.expires_at = now + 60
                if not await self.redis.eval("""
                    if not redis.call('GETDEL', KEYS[1]) then return 0 end
                    redis.call('ZREM', KEYS[2], KEYS[1])
                    redis.call('SET', KEYS[3], ARGV[1], 'EX', 60)
                    return 1
                """, 3, key, "mcp:oauth:pending-index", f"mcp:oauth:code:{code.code}",
                    code.model_dump_json()):
                    return Response(status_code=400, headers=headers)
                return RedirectResponse(
                    construct_redirect_uri(
                        str(code.redirect_uri), code=code.code, state=state, iss=self.issuer_url,
                    ),
                    status_code=303, headers=headers,
                )
            message = "<p>Неверный токен.</p>"

        return HTMLResponse(
            '<!doctype html><html lang="ru"><meta charset="utf-8"><title>Sleeptery MCP</title>'
            f'<h1>Доступ к Sleeptery MCP</h1><p>Приложение: {escape(code.redirect_uri.host or "")}</p>'
            f'{message}<form method="post"><label>MCP API-токен '
            '<input type="password" name="token" required></label> '
            '<button type="submit">Разрешить доступ</button></form></html>',
            status_code=401 if message else 200,
            headers=headers,
        )


class SleepteryMCP:
    def __init__(self):
        self.oauth = OAuthProvider()
        self.server = MCPServer(
            "Sleeptery AI MCP server",
            auth_server_provider=self.oauth,
            auth=self.oauth.settings,
        )
        self.server.custom_route(
            f"{self.oauth.login_path}/{{login_id}}", methods=["GET", "POST"],
        )(self.oauth.login)
        self._register_integrations()

    def _register_integrations(self):
        StSleepMCP(self.server)
        StDiaryMCP(self.server)
        StPostgreSQLMCP(self.server)
        StSupportMCP(self.server)

    async def _log_registered_tools(self):
        tools = await self.server.list_tools()
        log.info(f"Зарегистрировано MCP tools: {len(tools)}")
        for tool in tools:
            log.info(f"  ✓ {tool.name}")

    def run(self):
        with SSHTunnelForwarder(
            (config.PROD_IP, 22),
            ssh_username="root",
            ssh_pkey=config.SSH_KEY_PATH,
            remote_bind_address=("127.0.0.1", 8402),
        ) as tunnel:
            db_url = make_url(config.DB_AI_URL)

            config.DB_AI_URL = db_url.set(
                host="127.0.0.1",
                port=tunnel.local_bind_port,
            ).render_as_string(hide_password=False)

            log.info(
                f"SSH-туннель запущен: "
                f"127.0.0.1:{tunnel.local_bind_port} -> "
                f"{config.PROD_IP}:8402"
            )

            asyncio.run(self._log_registered_tools())

            log.info("Запускаем MCP сервер")

            self.server.run(
                transport="streamable-http",
                host="0.0.0.0",
                port=8800,
            )


app = SleepteryMCP()
server = app.server


if __name__ == "__main__":
    app.run()
