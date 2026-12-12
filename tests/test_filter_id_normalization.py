"""Filter ids written with the wrong peer prefix are matched to the archived chat."""

import unittest

from src.message_utils import normalize_configured_chat_ids


class TestFilterIdNormalization(unittest.TestCase):
    def test_normalize_configured_chat_ids_corrects_all_unambiguous_mismarks(self):
        """Mis-marked user/group/channel ids normalize to their archived canonical id."""
        existing = {1234567890, 123456789, -1002222222222, -333333333}
        configured = {
            -1001234567890,  # user mistakenly prefixed -100
            -123456789,  # user mistakenly prefixed -
            -2222222222,  # channel mistakenly prefixed - instead of -100
            333333333,  # basic group missing -
        }

        normalized, corrected, unresolved = normalize_configured_chat_ids(configured, existing)

        self.assertEqual(normalized, existing)
        self.assertEqual(corrected, 4)
        self.assertEqual(unresolved, 0)

    def test_normalize_configured_chat_ids_skips_ambiguous_collision(self):
        """If two peer types share a bare id in the archive, never guess."""
        existing = {123456789, -1000123456789}
        configured = {-123456789}

        normalized, corrected, unresolved = normalize_configured_chat_ids(configured, existing)

        self.assertEqual(normalized, {-123456789})
        self.assertEqual(corrected, 0)
        self.assertEqual(unresolved, 1)
