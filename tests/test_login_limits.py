import base64
from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from shop.client_ip import client_ip

PROXY = '172.18.0.3'


class ClientAddressTests(SimpleTestCase):
    def address(self, forwarded=None, remote=PROXY):
        headers = {'HTTP_X_FORWARDED_FOR': forwarded} if forwarded is not None else {}
        return client_ip(RequestFactory().get('/', REMOTE_ADDR=remote, **headers))

    @override_settings(TRUSTED_PROXY_COUNT=0)
    def test_forwarded_header_is_ignored_without_a_trusted_proxy(self):
        self.assertEqual(self.address('203.0.113.9'), PROXY)

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_only_the_entry_added_by_the_proxy_is_used(self):
        self.assertEqual(self.address('1.1.1.1, 203.0.113.9'), '203.0.113.9')
        self.assertEqual(self.address('garbage'), PROXY)
        self.assertEqual(self.address(), PROXY)

    @override_settings(TRUSTED_PROXY_COUNT=2)
    def test_two_proxies(self):
        self.assertEqual(self.address('1.1.1.1, 203.0.113.9, 198.51.100.7'), '203.0.113.9')
        self.assertEqual(self.address('198.51.100.7'), PROXY)

    @override_settings(TRUSTED_PROXY_COUNT=1)
    def test_ipv6_is_grouped_by_network(self):
        self.assertEqual(self.address('2001:db8:1:2:aaaa::1'), self.address('2001:db8:1:2:bbbb::2'))
        self.assertNotEqual(self.address('2001:db8:1:2::1'), self.address('2001:db8:1:3::1'))


@override_settings(PRIVATE_ACCESS_REQUIRED=False, TRUSTED_PROXY_COUNT=1)
class AdminLockoutTests(TestCase):
    def setUp(self):
        get_user_model().objects.create_superuser('owner', 'owner@example.com', 'unique-test-only-password')

    def login(self, ip, username, password):
        return self.client.post('/admin/login/', {'username': username, 'password': password}, secure=True,
                                REMOTE_ADDR=PROXY, HTTP_X_FORWARDED_FOR=ip).status_code

    def test_an_attacker_locks_out_only_themselves(self):
        for name in ['nobody', 'owner', 'owner', 'owner', 'owner', 'owner']:
            self.login('203.0.113.9', name, 'wrong')
        self.assertEqual(self.login('203.0.113.9', 'owner', 'unique-test-only-password'), 429)
        self.assertNotEqual(self.login('198.51.100.7', 'owner', 'unique-test-only-password'), 429)


@override_settings(PRIVATE_ACCESS_REQUIRED=True, PRIVATE_USERNAME='owner', TRUSTED_PROXY_COUNT=1,
                   PRIVATE_PASSWORD_HASH=make_password('test-only-private-password'))
class PreviewPasswordLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def visit(self, ip, password=None):
        headers = {}
        if password:
            headers['HTTP_AUTHORIZATION'] = 'Basic ' + base64.b64encode(f'owner:{password}'.encode()).decode()
        return self.client.get('/', secure=True, REMOTE_ADDR=PROXY, HTTP_X_FORWARDED_FOR=ip, **headers).status_code

    @override_settings(PRIVATE_FAILURE_LIMIT=3)
    def test_guessing_is_blocked_per_visitor(self):
        for _ in range(5):
            self.assertEqual(self.visit('203.0.113.9'), 401)  # No password sent: not a guess.
        self.assertEqual([self.visit('203.0.113.9', 'wrong') for _ in range(4)], [401, 401, 401, 429])
        self.assertEqual(self.visit('203.0.113.9', 'test-only-private-password'), 429)
        self.assertEqual(self.visit('198.51.100.7', 'test-only-private-password'), 200)
