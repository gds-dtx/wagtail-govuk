"""The /feedback form, one field per question block."""

from dataclasses import dataclass, field

from django import forms

# Hidden from people (and screen readers) but not from simple bots: a filled one is dropped.
HONEYPOT_FIELD = "website"

AT_LEAST_ONE_ANSWER = "Answer at least one question"

MAX_LENGTHS = {"text": 500, "comments": 10_000}


@dataclass
class Question:
    id: str
    kind: str
    question: str
    hint: str
    required: bool
    error_message: str
    options: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return f"q-{self.id}"

    def form_field(self) -> forms.Field:
        errors = {"required": self.error_message}
        if self.kind in MAX_LENGTHS:
            limit = MAX_LENGTHS[self.kind]
            errors["max_length"] = f"Your answer must be {limit:,} characters or fewer"
            return forms.CharField(required=self.required, max_length=limit, error_messages=errors)
        choices = [(option, option) for option in self.options]
        errors["invalid_choice"] = "Select an option from the list"
        if self.kind == "checkboxes":
            return forms.MultipleChoiceField(required=self.required, choices=choices, error_messages=errors)
        return forms.ChoiceField(required=self.required, choices=[("", "")] + choices, error_messages=errors)


@dataclass
class Information:
    id: str
    text: object  # RichText
    kind: str = "information"


def form_entries(stream) -> list[Question | Information]:
    """The form's questions and the text between them, in order."""
    entries = []
    for child in stream:
        value = child.value
        if child.block_type == "information":
            entries.append(Information(id=child.id, text=value))
            continue
        options = list(dict.fromkeys(o.strip() for o in value.get("options") or [] if o and o.strip()))
        if value.get("options") is not None and not options:
            continue  # a choice with nothing to choose
        entries.append(
            Question(
                id=child.id,
                kind=child.block_type,
                question=value["question"],
                hint=value.get("hint") or "",
                required=bool(value.get("mandatory")),
                error_message=value.get("error_message") or child.block.default_error,
                options=options,
            )
        )
    return entries


class FeedbackForm(forms.Form):
    referrer = forms.CharField(required=False, widget=forms.HiddenInput)

    def __init__(self, entries: list, *args, require_an_answer=True, offer_anonymous=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.entries = entries
        self.questions = questions = [entry for entry in entries if isinstance(entry, Question)]
        # A lone optional question under "at least one answer" is simply required.
        if require_an_answer and len(questions) == 1:
            questions[0].required = True
        # "At least one answer" only matters when every question is optional.
        self.needs_an_answer = require_an_answer and not any(q.required for q in questions)
        for question in questions:
            self.fields[question.name] = question.form_field()
        if offer_anonymous:
            self.fields["anonymous"] = forms.BooleanField(
                required=False,
                label="Send my feedback anonymously",
                help_text="We will not record your name, email address or account.",
            )
        self.fields[HONEYPOT_FIELD] = forms.CharField(required=False)

    def items(self) -> list[dict]:
        """What each entry's template needs."""
        items = []
        first_question = self.questions[0] if self.questions else None
        for question in self.entries:
            if isinstance(question, Information):
                items.append({"kind": question.kind, "text": question.text})
                continue
            field = self[question.name]
            field_id = field.auto_id
            describedby = []
            if question is first_question and self.needs_an_answer:
                describedby.append("feedback-hint")
                if self.non_field_errors():
                    describedby.append("feedback-error")
            if question.hint:
                describedby.append(f"{field_id}-hint")
            if field.errors:
                describedby.append(f"{field_id}-error")
            value = field.value()
            chosen = set(value) if isinstance(value, list) else {value}
            items.append(
                {
                    "kind": question.kind,
                    "id": field_id,
                    "name": field.html_name,
                    "label": question.question
                    + (" (optional)" if not question.required and not self.needs_an_answer else ""),
                    "hint": question.hint,
                    "errors": field.errors,
                    "value": "" if value is None or isinstance(value, list) else value,
                    "describedby": " ".join(describedby),
                    "options": [
                        {"id": field_id if n == 0 else f"{field_id}-{n + 1}", "value": option, "checked": option in chosen}
                        for n, option in enumerate(question.options)
                    ],
                }
            )
        return items

    def first_question_id(self) -> str:
        return self[self.questions[0].name].auto_id if self.questions else ""

    def clean(self):
        cleaned_data = super().clean()
        if self.needs_an_answer and not any(cleaned_data.get(q.name) for q in self.questions):
            raise forms.ValidationError(AT_LEAST_ONE_ANSWER, code="no_answers")
        return cleaned_data

    def is_bot(self) -> bool:
        return bool(self.cleaned_data.get(HONEYPOT_FIELD))

    def answers(self) -> list[dict]:
        """Each question as asked and its answer, so a later edit to the form leaves this intact."""
        return [
            {
                "id": question.id,
                "question": question.question,
                "answer": self.cleaned_data.get(question.name) or ([] if question.kind == "checkboxes" else ""),
            }
            for question in self.questions
        ]
