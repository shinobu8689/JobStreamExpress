import unittest

from job_cleaner import clean_job


class ExperienceFilterTests(unittest.TestCase):
    def test_rejects_minimum_experience_of_five_or_more_years(self):
        for requirement in (
            "5+ years of experience",
            "5 years of relevant technical experience",
            "5-7 years of experience",
        ):
            with self.subTest(requirement=requirement):
                result = clean_job(f"Role: Software Engineer\n\n{requirement}.")
                self.assertFalse(result.passed)
                self.assertIn(requirement, result.avoid_hits)

    def test_keeps_roles_with_lower_minimum_experience(self):
        for requirement in (
            "4 years of experience",
            "3-5 years of experience",
        ):
            with self.subTest(requirement=requirement):
                result = clean_job(f"Role: Software Engineer\n\n{requirement}.")
                self.assertTrue(result.passed)


class LooseCleaningTests(unittest.TestCase):
    def test_loose_mode_preserves_content_after_company_promo_heading(self):
        text = (
            "Role: Software Developer\n\n"
            "Required skills: Python\n\n"
            "About us\n"
            "Additional technical requirement: Kafka"
        )

        strict_result = clean_job(text)
        loose_result = clean_job(text, loose=True)

        self.assertNotIn("Kafka", strict_result.cleaned_text)
        self.assertIn("Kafka", loose_result.cleaned_text)


if __name__ == "__main__":
    unittest.main()
