"""The blocks editors build the feedback form from (Settings > Feedback): questions, and text between them."""

from wagtail import blocks


class _QuestionBlock(blocks.StructBlock):
    default_error = "Enter an answer"

    question = blocks.CharBlock(max_length=255)
    hint = blocks.CharBlock(
        required=False,
        max_length=500,
        help_text="Optional grey text under the question.",
    )
    # Not "required": a StructBlock child of that name would shadow Block.required.
    mandatory = blocks.BooleanBlock(
        required=False,
        label="Required",
        help_text="People must answer this question to send their feedback.",
    )
    error_message = blocks.CharBlock(
        required=False,
        max_length=255,
        help_text=(
            "Shown when a required question is not answered. Leave blank for “Enter an answer”, "
            "or “Select an option” for a choice."
        ),
    )


class TextQuestionBlock(_QuestionBlock):
    class Meta:
        icon = "edit"
        label = "Text box"


class CommentsQuestionBlock(_QuestionBlock):
    class Meta:
        icon = "doc-full"
        label = "Comments box"


class _ChoiceQuestionBlock(_QuestionBlock):
    default_error = "Select an option"

    options = blocks.ListBlock(blocks.CharBlock(max_length=255), min_num=2)


class DropdownQuestionBlock(_ChoiceQuestionBlock):
    class Meta:
        icon = "list-ul"
        label = "Dropdown"


class RadiosQuestionBlock(_ChoiceQuestionBlock):
    class Meta:
        icon = "radio-full"
        label = "Radio buttons"


class CheckboxesQuestionBlock(_ChoiceQuestionBlock):
    default_error = "Select at least one option"

    options = blocks.ListBlock(blocks.CharBlock(max_length=255), min_num=1)

    class Meta:
        icon = "tick-inverse"
        label = "Checkboxes"


class InformationBlock(blocks.RichTextBlock):
    def __init__(self, **kwargs):
        kwargs.setdefault(
            "features", ["h2", "h3", "bold", "italic", "link", "ul", "ol", "inset-text", "line-break"]
        )
        super().__init__(**kwargs)

    class Meta:
        icon = "pilcrow"
        label = "Information"
        help_text = "Text shown between the questions, such as a heading or more about what to include."


class FeedbackQuestionsBlock(blocks.StreamBlock):
    text = TextQuestionBlock()
    comments = CommentsQuestionBlock()
    dropdown = DropdownQuestionBlock()
    radios = RadiosQuestionBlock()
    checkboxes = CheckboxesQuestionBlock()
    information = InformationBlock()
