# Copyright 2017 Red Hat Inc.
#
#    Licensed under the Apache License, Version 2.0 (the "License"); you may
#    not use this file except in compliance with the License. You may obtain
#    a copy of the License at
#
#         http://www.apache.org/licenses/LICENSE-2.0
#
#    Unless required by applicable law or agreed to in writing, software
#    distributed under the License is distributed on an "AS IS" BASIS, WITHOUT
#    WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied. See the
#    License for the specific language governing permissions and limitations
#    under the License.

import copy
import threading
from unittest import mock

from oslo_config import cfg
from oslo_utils import timeutils
from oslotest import base
from tooz import hashring

from networking_baremetal.agent import ironic_neutron_agent

CONF = cfg.CONF


def fake_notification():
    return (mock.Mock(),
            'publisher_id',
            'event_type',
            {'id': 'agent_id',
             'host': 'agent_host',
             'timestamp': timeutils.utcnow_ts()},
            'metadata')


class TestHashRingMemberManagerNotificationEndpoint(base.BaseTestCase):
    def setUp(self):
        super(TestHashRingMemberManagerNotificationEndpoint, self).setUp()
        # Create instance without agent_id for backward compatibility tests
        self.member_manager = (
            ironic_neutron_agent.HashRingMemberManagerNotificationEndpoint())
        self.member_manager.members = []
        self.old_timestamp = 1517874977

    @mock.patch.object(ironic_neutron_agent.LOG, 'info', autospec=True)
    def test_notification_info_add_new_agent(self, mock_log):
        self.member_manager.hashring = mock.Mock()
        ctxt, publisher_id, event_type, payload, metadata = fake_notification()
        self.member_manager.info(ctxt, publisher_id, event_type, payload,
                                 metadata)
        self.member_manager.hashring.add_node.assert_called_with(payload['id'])
        self.assertEqual(payload, self.member_manager.members[0])
        self.assertEqual(1, mock_log.call_count)

    def test_notification_info_update_timestamp(self):
        self.member_manager.hashring = mock.Mock()
        ctxt, publisher_id, event_type, payload, metadata = fake_notification()
        # Set an old timestamp, and insert into members
        payload['timestamp'] = self.old_timestamp
        self.member_manager.members.append(copy.deepcopy(payload))
        # Reset timestamp, and simulate notification, add_node not called
        # Timestamp in member manager is updated.
        payload['timestamp'] = timeutils.utcnow_ts()
        self.assertNotEqual(payload['timestamp'],
                            self.member_manager.members[0]['timestamp'])
        self.member_manager.info(ctxt, publisher_id, event_type, payload,
                                 metadata)
        self.member_manager.hashring.add_node.assert_not_called()
        self.assertEqual(payload['timestamp'],
                         self.member_manager.members[0]['timestamp'])

    @mock.patch.object(ironic_neutron_agent.LOG, 'info', autospec=True)
    def test_remove_old_members(self, mock_log):
        self.member_manager.hashring = mock.Mock()
        # A member that has not checked in for a while is removed.
        self.member_manager.members.append(
            {'id': 'old_id', 'host': 'old_host',
             'timestamp': self.old_timestamp})
        ctxt, publisher_id, event_type, payload, metadata = fake_notification()
        self.member_manager.info(ctxt, publisher_id, event_type, payload,
                                 metadata)
        self.member_manager.hashring.remove_node.assert_called_with('old_id')
        self.assertEqual([payload], self.member_manager.members)
        self.assertEqual(2, mock_log.call_count)

    def test_old_heartbeat_adds_no_member(self):
        # For example an old agent's heartbeat replayed from a backlog.
        self.member_manager.hashring = mock.Mock()
        ctxt, publisher_id, event_type, payload, metadata = fake_notification()
        payload['timestamp'] = self.old_timestamp
        self.member_manager.info(ctxt, publisher_id, event_type, payload,
                                 metadata)
        self.member_manager.hashring.add_node.assert_not_called()
        self.assertEqual([], self.member_manager.members)


class TestHashRingMemberManagerHeartbeats(base.BaseTestCase):
    def setUp(self):
        super().setUp()
        self.member_manager = (
            ironic_neutron_agent.HashRingMemberManagerNotificationEndpoint())
        self.member_manager.members = []
        self.ring = hashring.HashRing([])
        self.member_manager.hashring = self.ring
        self.now = timeutils.utcnow_ts()
        patcher = mock.patch.object(timeutils, 'utcnow_ts', autospec=True,
                                    return_value=self.now)
        self.utcnow_ts = patcher.start()
        self.addCleanup(patcher.stop)
        # Members expire after report_interval * 3.
        self.expiry = CONF.AGENT.report_interval * 3

    def _advance(self, seconds):
        self.now += seconds
        self.utcnow_ts.return_value = self.now

    def _heartbeat(self, member_id, age=0):
        payload = {'id': member_id, 'host': 'host-' + member_id,
                   'timestamp': self.now - age}
        self.member_manager.info(mock.Mock(), 'publisher_id', 'event_type',
                                 payload, 'metadata')

    def _member_ids(self):
        return [member['id'] for member in self.member_manager.members]

    def test_concurrent_heartbeats_add_member_once(self):
        # Two threads handle the same heartbeat at once, for example the
        # agent's two listeners. Without the lock, both pass the membership
        # check before either adds the member.
        both_adding = threading.Barrier(2, timeout=1)
        add_node = self.ring.add_node

        def slow_add_node(node):
            try:
                both_adding.wait()
            except threading.BrokenBarrierError:
                pass
            add_node(node)

        with mock.patch.object(self.ring, 'add_node', autospec=True,
                               side_effect=slow_add_node) as add_mock:
            threads = [threading.Thread(target=self._heartbeat,
                                        args=('live',)) for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        add_mock.assert_called_once_with('live')
        self.assertEqual(['live'], self._member_ids())

    def test_late_heartbeat_keeps_live_member(self):
        # A listener reading a backlog delivers an older heartbeat of a
        # member after a newer one.
        self._heartbeat('live')
        self._heartbeat('live', age=self.expiry + 10)
        self.assertEqual(self.now,
                         self.member_manager.members[0]['timestamp'])
        self.assertIn('live', self.ring.nodes)

    def test_expired_members_all_removed(self):
        for member_id in ('a', 'b', 'c'):
            self._heartbeat(member_id)
        self._advance(self.expiry + 10)
        self._heartbeat('live')
        self.assertEqual(['live'], self._member_ids())
        self.assertEqual({'live'}, set(self.ring.nodes))

    def test_member_missing_from_ring_still_removed(self):
        self._heartbeat('gone')
        self.ring.remove_node('gone')
        self._advance(self.expiry + 10)
        with mock.patch.object(ironic_neutron_agent.LOG, 'exception',
                               autospec=True) as log_exception:
            self._heartbeat('live')
            self._heartbeat('live')
        log_exception.assert_called_once()
        self.assertEqual(['live'], self._member_ids())
