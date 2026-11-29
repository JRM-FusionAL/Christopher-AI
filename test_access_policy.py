"""Exercise the actual HTTP and local turns without external adapters."""
import json
import unittest
import tempfile
import time
from pathlib import Path
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from owner_access import OwnerAccess
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient
import christopher as c


def proposal(tool, params):
    return 'TOOL_CALL: ' + json.dumps({'tool': tool, 'params': params})


class CallerPolicy(unittest.TestCase):
    def setUp(self):
        self.loader = Mock(return_value=('fixture context', []))
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        policy = OwnerAccess('https://fixture.cloudflareaccess.com', 'fixture-app', 'owner')
        policy.keys = Mock()
        policy.keys.get_signing_key_from_jwt.return_value.key = key.public_key()
        claims = dict(iss=policy.issuer, aud=policy.audience, sub='owner', iat=int(time.time()), exp=int(time.time())+120)
        def headers(**overrides):
            return {'Cf-Access-Jwt-Assertion': jwt.encode(claims | overrides, key, algorithm='RS256')}
        self.auth = headers()
        wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.rejected = [{}, {'Cf-Access-Jwt-Assertion': jwt.encode(claims, wrong_key, algorithm='RS256')}, headers(sub='other'), headers(aud='different'), headers(exp=1),
                         headers(iss='other'), {'Cf-Access-Authenticated-User-Email': 'owner'}]
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.client = TestClient(c.build_server_app(policy, self.loader, self.root))
        self.path = '/v1/chat/completions'
        self.body = {'messages': [{'role': 'user', 'content': 'test turn'}]}

    @patch.object(c, 'chat_completion')
    def test_identity_before_body_context_or_inference(self, model):
        for headers in self.rejected:
            response = self.client.post(self.path, headers=headers, content=b'invalid json')
            self.assertEqual(401, response.status_code)
        self.loader.assert_not_called()
        model.assert_not_called()

    @patch.object(c.requests, 'post')
    @patch.object(c, 'chat_completion', return_value='ordinary reply')
    def test_owner_chat_and_confirmed_tools(self, model, upstream):
        upstream.return_value.json.return_value = {}
        def turn(content='test', auth=None):
            return self.client.post(self.path, headers=self.auth if auth is None else auth,
                                    json={'messages':[{'role':'user','content':content}]})
        self.assertEqual('ordinary reply', turn().json()['choices'][0]['message']['content'])
        self.assertIn('fixture context', str(model.call_args))
        for tool in sorted(c.TOOLS):
            model.return_value = proposal(tool, {'channel':'fixture'})
            reply = turn().json()['choices'][0]['message']['content']
            command = '/approve ' + reply.split('/approve ')[1].split()[0]
            upstream.assert_not_called()
            self.assertEqual(401, turn(command, self.rejected[2]).status_code)
            result = turn(command)
            self.assertEqual(200, result.status_code)
            self.assertNotIn('Tool error', result.text)
            upstream.assert_called_once()
            self.assertEqual({'channel':'fixture'}, upstream.call_args.kwargs['json'])
            self.assertIn('unavailable', turn(command).text)
            upstream.assert_called_once()
            upstream.reset_mock()
        model.return_value = proposal('unknown', {})
        self.assertIn('denied', turn().text)
        upstream.assert_not_called()

    @patch.object(c, 'is_server_reachable', return_value=True)
    @patch.object(c, 'chat_completion')
    def test_health_is_minimal_and_everything_else_is_owner_only(self, model, reachable):
        (self.root/'history.md').write_text('entire document')
        (self.root/'.private.md').write_text('hidden')
        (self.root/'alias.md').symlink_to(self.root/'history.md')
        health = self.client.get('/health')
        self.assertEqual(200, health.status_code)
        self.assertEqual({'status', 'llm'}, set(health.json()))
        self.assertEqual('no-store', health.headers['cache-control'])
        self.loader.assert_not_called()
        model.assert_not_called()
        for method in ('post', 'head', 'put'):
            self.assertEqual(401, getattr(self.client, method)('/health').status_code)
        self.assertEqual(401, self.client.get('/health/extra').status_code)
        for path in ('/v1/knowledge', '/v1/knowledge/history.md'):
            for headers in self.rejected:
                self.assertEqual(401, self.client.get(path, headers=headers).status_code)
        self.assertEqual(401, self.client.post(self.path, json=self.body).status_code)
        self.assertEqual(['history.md'],self.client.get('/v1/knowledge',headers=self.auth).json())
        self.assertEqual('entire document',self.client.get('/v1/knowledge/history.md',headers=self.auth).text)
        for name in ('.private.md','alias.md'):
            self.assertEqual(404,self.client.get('/v1/knowledge/'+name,headers=self.auth).status_code)
        self.loader.assert_not_called()
        model.assert_not_called()

    @patch.object(c.requests, 'post')
    @patch.object(c, 'chat_completion')
    def test_local_approval_is_once_for_displayed_action(self, model, upstream):
        params = {'channel': 'fixture', 'text': 'hello'}
        action = proposal('slack_send', params)
        model.side_effect = [action, 'done', action]
        with patch.object(c.sys.stdin, 'isatty', return_value=True), \
             patch.object(c.sys.stdout, 'isatty', return_value=True), \
             patch.object(c.secrets, 'token_hex', side_effect=['first', 'audit1', 'second', 'audit2']), \
             patch('builtins.input', side_effect=['first', 'first']):
            self.assertEqual('done', c.run_turn([], 'send', False))
            self.assertEqual('Tool request denied.', c.run_turn([], 'send again', False))
        upstream.assert_called_once()
        self.assertEqual(params, upstream.call_args.kwargs['json'])
        self.assertTrue(upstream.call_args.args[0].endswith('/slack/send'))

    @patch.object(c.requests, 'post')
    def test_local_headless_and_expired_denied(self, upstream):
        with patch.object(c.sys.stdin, 'isatty', return_value=False):
            self.assertEqual('Tool request denied.', c.call_tool('stripe_customer_lookup', {}, caller='local-operator'))
        with patch.object(c.sys.stdin, 'isatty', return_value=True), \
             patch.object(c.sys.stdout, 'isatty', return_value=True), \
             patch.object(c.secrets, 'token_hex', return_value='code'), \
             patch.object(c.time, 'monotonic', side_effect=[0,61]), \
             patch('builtins.input', return_value='code'):
            self.assertEqual('Tool request denied.', c.call_tool('github_create_issue', {}, caller='local-operator'))
        upstream.assert_not_called()


if __name__ == '__main__':
    unittest.main()
