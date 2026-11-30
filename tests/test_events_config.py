import os
import unittest
from unittest.mock import patch

from services.events.config import EventsConfig


class EventsConfigTests(unittest.TestCase):
    def test_ids_are_loaded_from_environment_without_embedded_defaults(self):
        with patch.dict(
            os.environ,
            {
                "EVENT_ANNOUNCEMENT_CHANNEL_ID": "123",
                "EVENT_COORDINATOR_ROLE_ID": "456",
                "EVENTS_GOOGLE_SHEET_ID": "sheet-from-environment",
                "EVENT_ACTIVITY_CHECK_TEST_COORDINATOR_ID": "789",
                "EVENT_CLAIM_NOTIFICATION_USER_ONE_ID": "101",
                "EVENT_CLAIM_NOTIFICATION_USER_TWO_ID": "202",
            },
            clear=True,
        ):
            config = EventsConfig.from_env()

        self.assertEqual(config.announcement_channel_id, 123)
        self.assertEqual(config.coordinator_role_id, 456)
        self.assertEqual(config.sheet_id, "sheet-from-environment")
        self.assertEqual(config.activity_check_test_coordinator_id, 789)
        self.assertEqual(config.claim_notification_user_one_id, 101)
        self.assertEqual(config.claim_notification_user_two_id, 202)
        self.assertFalse(config.activity_check_test_mode)
        self.assertEqual(config.leader_role_id, 0)
        self.assertEqual(config.staff_role_id, 0)
        self.assertEqual(config.executive_role_id, 0)
        self.assertEqual(config.manager_role_id, 0)
        self.assertEqual(config.owner_user_id, 0)
        self.assertEqual(config.marketing_manager_user_id, 0)
        self.assertEqual(config.activity_check_channel_id, 0)
        self.assertEqual(config.activity_check_role_one_id, 0)
        self.assertEqual(config.activity_check_role_two_id, 0)
        self.assertEqual(config.activity_check_guild_id, 0)

    def test_test_recipient_defaults_to_unconfigured(self):
        with patch.dict(os.environ, {}, clear=True):
            config = EventsConfig.from_env()

        self.assertEqual(config.activity_check_test_coordinator_id, 0)
        self.assertEqual(config.claim_notification_user_one_id, 0)
        self.assertEqual(config.claim_notification_user_two_id, 0)
        self.assertFalse(config.activity_check_test_mode)


if __name__ == "__main__":
    unittest.main()
