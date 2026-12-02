import unittest
from unittest.mock import Mock, patch
import app as module

class RouterIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.client = module.app.test_client()
        self.patches = [patch.object(module, "API_TOKEN", "original-client-token"),
                        patch.object(module, "ROUTER_API_TOKEN", "separate-router-secret"),
                        patch.object(module, "API_KEY", "legacy-key-must-not-be-used")]
        for p in self.patches: p.start()
        self.addCleanup(lambda: [p.stop() for p in reversed(self.patches)])

    def reply(self, text):
        return Mock(status_code=200, json=lambda: {"text": text, "provider": "openai", "model": "gpt-6-luna"})

    def test_existing_client_auth_and_health_contract(self):
        with patch.object(module.requests, "post") as send:
            response = self.client.post("/v1/translate", json={"text": "Hello", "targets": ["pl"]})
            self.assertEqual(response.status_code, 401)
            send.assert_not_called()
        response = self.client.get("/v1/health")
        self.assertEqual(response.json, {"status": "ok"})
        self.assertEqual(response.headers["X-AI-Routing"], "central")

    def test_both_output_formats_use_only_the_central_router(self):
        for output in ["map", "list"]:
            with self.subTest(output=output), patch.object(module.requests, "post", return_value=self.reply('{"pl":"Czesc","ru":"Привет"}')) as send:
                response = self.client.post("/v1/translate", headers={"X-API-Token": "original-client-token"}, json={"text": "Hello", "targets": ["pl", "ru"], "output": output})
                self.assertEqual(response.status_code, 200)
                call = send.call_args
                self.assertEqual(call.args[0], module.AI_ROUTER_URL)
                self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer separate-router-secret")
                self.assertEqual(call.kwargs["json"]["targets"], ["pl", "ru"])
                self.assertIn("source_text:\nHello", call.kwargs["json"]["messages"][1]["content"])
                self.assertFalse(call.kwargs["allow_redirects"])
                expected = {"pl": "Czesc", "ru": "Привет"} if output == "map" else [{"lang": "pl", "translation": "Czesc"}, {"lang": "ru", "translation": "Привет"}]
                self.assertEqual(response.json["translations"], expected)

    def test_legacy_ui_preserves_plain_text_response(self):
        with patch.object(module.requests, "post", return_value=self.reply("Polish: Czesc")) as send:
            response = self.client.post("/translate", json={"text": "Hello", "languages": ["польский"]})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json["translation"], "Polish: Czesc")
            self.assertNotIn("targets", send.call_args.kwargs["json"])

    def test_router_failure_never_falls_back_to_a_stale_local_provider_key(self):
        with patch.object(module.requests, "post", return_value=Mock(status_code=502)) as send:
            with self.assertRaisesRegex(RuntimeError, "HTTP 502"):
                module._call_model([{"role": "user", "content": "Hello"}])
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[0], module.AI_ROUTER_URL)

    def test_provider_key_not_required_after_router_setup(self):
        with patch.object(module, "API_KEY", None), patch.object(module.requests, "post", return_value=self.reply('{"pl":"Czesc"}')):
            response = self.client.post("/v1/translate", headers={"X-API-Token": "original-client-token"}, json={"text": "Hello", "targets": ["pl"]})
            self.assertEqual(response.status_code, 200)

    def test_staged_rollout_keeps_original_direct_mode_until_token_is_set(self):
        with patch.object(module, "ROUTER_API_TOKEN", None), patch.object(module, "_call_xai_chat_direct", return_value="original mode") as direct:
            self.assertEqual(module._call_model([{"role": "user", "content": "Hello"}]), "original mode")
            direct.assert_called_once()

if __name__ == "__main__": unittest.main()
