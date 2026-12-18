"""AI bodies with every labelled point in one paragraph get one bullet per point."""

import pytest

from apps.projects.formatting import split_labelled_bullets
from apps.projects.models import ProjectUpdate

RUN_ON = (
    "**Готово:** демо-доступ до даних ([FABS-100](task:1)). **В роботі:** ширші відповіді; злиття даних. "
    "**Ризик:** майлстоун «FABS v2» минув. **Далі:** розібратися зі збоями."
)


class TestSplit:
    def test_a_run_on_paragraph_becomes_one_bullet_per_label(self):
        assert split_labelled_bullets(RUN_ON).splitlines() == [
            "- **Готово:** демо-доступ до даних ([FABS-100](task:1)).",
            "- **В роботі:** ширші відповіді; злиття даних.",
            "- **Ризик:** майлстоун «FABS v2» минув.",
            "- **Далі:** розібратися зі збоями.",
        ]

    def test_a_bullet_holding_two_labels_is_split_too(self):
        assert split_labelled_bullets("- **Done:** a. **Next**: b").splitlines() == [
            "- **Done:** a.",
            "- **Next**: b",
        ]

    def test_text_before_the_first_label_stays_above_the_list(self):
        assert split_labelled_bullets("Quiet week. **Done:** a. **Next:** b.").splitlines() == [
            "Quiet week.",
            "",
            "- **Done:** a.",
            "- **Next:** b.",
        ]

    def test_well_formed_bullets_and_single_labels_are_left_alone(self):
        text = "- **Done:** a.\n- **Next:** b.\n\n**Note:** one label only, and **bold** words."
        assert split_labelled_bullets(text) == text


@pytest.mark.django_db
class TestDisplayBody:
    def test_ai_updates_are_split_and_peoples_are_not(self):
        ai = ProjectUpdate(kind=ProjectUpdate.KIND_WEEKLY, body=RUN_ON)
        manual = ProjectUpdate(kind=ProjectUpdate.KIND_MANUAL, body=RUN_ON)
        assert ai.display_body.count("\n- ") == 3
        assert manual.display_body == RUN_ON
