import asyncio
import os
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from server import OAuthProvider, OAuthClientInformationFull, AuthorizationParams, Request, TokenError


class OAuthRedisTest(unittest.IsolatedAsyncioTestCase):
    async def test_restart_and_replay(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            sock = folder + "/redis.sock"

            async def start():
                proc = subprocess.Popen([
                    "redis-server", "--port", "0", "--unixsocket", sock,
                    "--dir", folder, "--appendonly", "yes", "--save", "",
                ])
                self.addCleanup(proc.wait, 5)
                self.addCleanup(proc.terminate)
                for _ in range(100):
                    if os.path.exists(sock):
                        return proc
                    await asyncio.sleep(.02)
                self.fail("Redis startup failed")

            with patch.dict(os.environ, MCP_REDIS_URL="unix://" + sock):
                first, second = OAuthProvider(), OAuthProvider()
            self.addAsyncCleanup(first.redis.aclose)
            self.addAsyncCleanup(second.redis.aclose)
            proc = await start()
            client = OAuthClientInformationFull(
                client_id="test", redirect_uris=["https://example.org/callback"],
                grant_types=["authorization_code", "refresh_token"],
            )
            await first.register_client(client)
            url = await first.authorize(client, AuthorizationParams(
                state="state", scopes=None, code_challenge="x" * 43,
                redirect_uri=client.redirect_uris[0], redirect_uri_provided_explicitly=True,
            ))
            proc.terminate()
            proc.wait(5)
            await start()
            self.assertEqual(await second.get_client("test"), client)

            async def receive():
                return {"type": "http.request", "body": b"token=test"}

            request = Request(dict(type="http", method="POST",
                                   headers=[(b"origin", second.issuer_url.encode())],
                                   path_params={"login_id": url.split("/")[-1]}), receive)
            with patch.object(second, "_matches_api_token", return_value=True):
                response = await second.login(request)
                self.assertEqual((await first.login(request)).status_code, 400)
            query = parse_qs(urlsplit(response.headers["location"]).query)
            self.assertEqual(query["state"], ["state"])
            code = await second.load_authorization_code(client, query["code"][0])
            results = await asyncio.gather(
                *(p.exchange_authorization_code(client, code) for p in (first, second)),
                return_exceptions=True,
            )
            self.assertEqual(sum(isinstance(r, TokenError) for r in results), 1, results)
            token = next(r for r in results if not isinstance(r, Exception))
            self.assertTrue(await first.load_access_token(token.access_token))
            refresh = await second.load_refresh_token(client, token.refresh_token)
            await first.exchange_refresh_token(client, refresh, refresh.scopes)
            with self.assertRaises(TokenError):
                await second.exchange_refresh_token(client, refresh, refresh.scopes)
