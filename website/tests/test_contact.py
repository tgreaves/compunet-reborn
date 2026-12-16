#!/usr/bin/env python3
"""Regression tests for the contact form's spam protection.

Run:  python website/tests/test_contact.py            (or -v)

Every message is an email to a real inbox, so these guard the four checks that
stand in front of it (see the comment above `contact` in app.py): a honeypot, a
minimum time on the page, a per-address hourly cap, and Cloudflare Turnstile.

No network: email, the audit API and Cloudflare are all replaced, so what each
test asserts is what the site WOULD have sent and recorded.
"""

import os
import sys
import time
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_WEBSITE = os.path.dirname(_HERE)

sys.path.insert(0, _WEBSITE)

import app as site                                # noqa: E402

TOKEN = 'the-real-token'
GOOD = {'name': 'Zardoz', 'email': 'zardoz@example.com',
        'message': 'Hello from 1986.', '_csrf': TOKEN}


class _Response:
    def __init__(self, body):
        self._body = body

    def json(self):
        return self._body


class ContactTestCase(unittest.TestCase):
    """A client whose session has a CSRF token and saw the form long enough ago,
    with email, audit and Turnstile captured."""

    turnstile = False

    def setUp(self):
        site.app.config['TESTING'] = True
        site.app.secret_key = 'test-secret'
        self.c = site.app.test_client()
        self.shown(seconds_ago=60)
        site._contact_sent.clear()

        self.sent = []
        self.audited = []
        patches = [
            mock.patch.object(site, '_send_email', side_effect=self._send),
            mock.patch.object(site, '_audit_event', side_effect=self._audit),
            mock.patch.object(site, 'TURNSTILE_SITE_KEY',
                              'site-key' if self.turnstile else ''),
            mock.patch.object(site, 'TURNSTILE_SECRET_KEY',
                              'secret-key' if self.turnstile else ''),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def _send(self, **kw):
        self.sent.append(kw)
        return True

    def _audit(self, event, user=None, **details):
        self.audited.append(dict(details, event=event, user=user))

    def shown(self, seconds_ago):
        with self.c.session_transaction() as s:
            s['_csrf'] = TOKEN
            s['contact_shown'] = time.time() - seconds_ago

    def post(self, **changes):
        data = dict(GOOD, **changes)
        return self.c.post('/contact', data=data,
                           headers={'CF-Connecting-IP': '203.0.113.7'})

    def reasons(self):
        return [a.get('reason') for a in self.audited
                if a['event'] == 'contact_message_refused']


class AGenuineMessageIsSent(ContactTestCase):

    def test_it_is_emailed_and_audited(self):
        resp = self.post()
        self.assertIn(b'Message sent', resp.data)
        self.assertEqual(1, len(self.sent))
        self.assertIn('Zardoz', self.sent[0]['subject'])
        self.assertEqual(['contact_message_sent'],
                         [a['event'] for a in self.audited])
        entry = self.audited[0]
        self.assertEqual('203.0.113.7', entry['ip'])
        self.assertEqual('zardoz@example.com', entry['email'])
        self.assertTrue(entry['delivered'])

    def test_the_audit_never_carries_the_message(self):
        self.post()
        self.assertNotIn('Hello from 1986.', repr(self.audited))

    def test_a_failed_delivery_is_recorded_as_such(self):
        with mock.patch.object(site, '_send_email', return_value=False):
            self.post()
        self.assertFalse(self.audited[0]['delivered'])


class BotsAreDiscardedSilently(ContactTestCase):
    """The reply is the ordinary success, so a bot learns nothing."""

    def test_a_filled_honeypot_sends_nothing(self):
        resp = self.post(**{site.CONTACT_HONEYPOT_FIELD: 'http://spam.example'})
        self.assertIn(b'Message sent', resp.data)
        self.assertEqual([], self.sent)
        self.assertEqual(['honeypot'], self.reasons())

    def test_sending_within_seconds_of_the_form_sends_nothing(self):
        self.shown(seconds_ago=1)
        resp = self.post()
        self.assertIn(b'Message sent', resp.data)
        self.assertEqual([], self.sent)
        self.assertEqual(['too_fast'], self.reasons())

    def test_sending_without_ever_being_shown_the_form_sends_nothing(self):
        with self.c.session_transaction() as s:
            s.pop('contact_shown', None)
        self.post()
        self.assertEqual([], self.sent)
        self.assertEqual(['too_fast'], self.reasons())

    def test_the_honeypot_is_in_the_form_and_empty(self):
        html = self.c.get('/contact').get_data(as_text=True)
        self.assertIn('name="%s" value=""' % site.CONTACT_HONEYPOT_FIELD, html)


class APersonIsToldAndKeepsTheirMessage(ContactTestCase):

    def test_a_missing_field_keeps_what_was_typed(self):
        resp = self.post(email='')
        self.assertIn(b'Please fill in all fields', resp.data)
        self.assertIn(b'Hello from 1986.', resp.data)
        self.assertEqual([], self.sent)

    def test_correcting_a_field_does_not_restart_the_clock(self):
        """The clock starts when the form is first shown; the error page must
        not reset it, or a quick fix would be discarded as a bot."""
        self.shown(seconds_ago=60)
        self.post(email='')
        self.post()
        self.assertEqual(1, len(self.sent))

    def test_the_hourly_cap_refuses_openly(self):
        for _ in range(site.CONTACT_MAX_PER_HOUR):
            self.shown(seconds_ago=60)
            self.post()
        self.shown(seconds_ago=60)
        resp = self.post()
        self.assertEqual(site.CONTACT_MAX_PER_HOUR, len(self.sent))
        self.assertIn(b'try again', resp.data.lower())
        self.assertIn(b'Hello from 1986.', resp.data)
        self.assertEqual(['rate_limited'], self.reasons())

    def test_the_cap_is_per_address(self):
        for _ in range(site.CONTACT_MAX_PER_HOUR):
            self.shown(seconds_ago=60)
            self.post()
        self.shown(seconds_ago=60)
        self.c.post('/contact', data=GOOD,
                    headers={'CF-Connecting-IP': '198.51.100.2'})
        self.assertEqual(site.CONTACT_MAX_PER_HOUR + 1, len(self.sent))


class WithoutKeysTurnstileIsSkipped(ContactTestCase):

    def test_no_widget_and_no_call_to_cloudflare(self):
        with mock.patch.object(site.requests, 'post') as cf:
            html = self.c.get('/contact').get_data(as_text=True)
            self.post()
        self.assertNotIn('cf-turnstile', html)
        cf.assert_not_called()
        self.assertEqual(1, len(self.sent))


class WithKeysTurnstileIsRequired(ContactTestCase):

    turnstile = True

    def test_the_widget_is_on_the_page(self):
        html = self.c.get('/contact').get_data(as_text=True)
        self.assertIn('class="cf-turnstile" data-sitekey="site-key"', html)
        self.assertIn('challenges.cloudflare.com/turnstile/v0/api.js', html)

    def test_a_good_token_is_checked_and_the_message_sent(self):
        with mock.patch.object(site.requests, 'post',
                               return_value=_Response({'success': True})) as cf:
            self.post(**{'cf-turnstile-response': 'tok'})
        sent = cf.call_args.kwargs['data']
        self.assertEqual(('secret-key', 'tok', '203.0.113.7'),
                         (sent['secret'], sent['response'], sent['remoteip']))
        self.assertEqual(1, len(self.sent))

    def test_no_token_is_refused_without_asking_cloudflare(self):
        with mock.patch.object(site.requests, 'post') as cf:
            resp = self.post()
        cf.assert_not_called()
        self.assertEqual([], self.sent)
        self.assertIn(b'Hello from 1986.', resp.data)
        self.assertEqual(['captcha_failed'], self.reasons())

    def test_a_rejected_token_is_refused(self):
        with mock.patch.object(site.requests, 'post', return_value=_Response(
                {'success': False, 'error-codes': ['invalid-input-response']})):
            self.post(**{'cf-turnstile-response': 'forged'})
        self.assertEqual([], self.sent)
        self.assertEqual(['captcha_failed'], self.reasons())

    def test_cloudflare_unreachable_fails_closed(self):
        with mock.patch.object(site.requests, 'post',
                               side_effect=site.requests.ConnectionError('down')):
            resp = self.post(**{'cf-turnstile-response': 'tok'})
        self.assertEqual([], self.sent)
        self.assertIn(b'has not been sent', resp.data)
        self.assertEqual(['captcha_unavailable'], self.reasons())


if __name__ == '__main__':
    unittest.main()
