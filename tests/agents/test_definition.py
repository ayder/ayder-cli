"""Real agent files, header validation and the lossless writer."""

import pytest

from ayder_cli.agents.definition import AgentDefinition


def read(tmp_path, text, filename="A-b_9.md"):
    path = tmp_path / filename
    path.write_bytes(text.encode())
    return AgentDefinition.parse(path.name, path.read_bytes().decode())


def test_headerless_defaults(tmp_path):
    for text in ("# Title\n---\nbody\n", "--- \ntext", ""):
        assert read(tmp_path, text) == AgentDefinition(name="A-b_9", system_prompt=text)


FULL = """---
description = "Review"
provider = "remote"
model = "M"
temperature = "0.2"
max_context_tokens = "8192"
num_ctx = 65536
max_output_tokens = "256"
max_iterations = "7"
thinking = false
skills = ["review"]
tools = ["*", "read_*"]
deny_tools = ["bash"]
context = "preserved"
---

Body
"""


def test_header_and_overrides(tmp_path):
    definition = read(tmp_path, FULL)
    assert definition.description == "Review"
    assert definition.provider == "remote"
    assert definition.system_prompt == "\nBody\n"
    assert definition.context == "preserved"
    assert definition.skills == ["review"]
    assert definition.max_iterations == 7
    assert definition.tools == ["*", "read_*"]
    assert definition.deny_tools == ["bash"]
    assert definition.overrides() == {
        "model": "M",
        "temperature": 0.2,
        "max_context_tokens": 8192,
        "max_output_tokens": 256,
        "think": False,
        "reasoning_effort": None,
    }
    for skills in ('"none"', "[]"):
        item = read(
            tmp_path,
            f'---\ntools=["agent*"]\ndeny_tools=["*"]\nskills={skills}\nthink="low"\n---',
        )
        assert (item.tools, item.deny_tools) == (["agent*"], ["*"])
        assert (item.skills, item.think) == ("none", "low")


INVALID = [
    ("open.md", "---\nmodel='x'\n--- \n", "unclosed"),
    ("toml.md", "---\nmodel=[\n---", "TOML"),
    ("bad.name.md", "body", "name"),
    *[
        (f"{key}.md", f"---\n{key}={value}\n---", key)
        for key, value in {
            "base_url": '"SECRET"',
            "api_key": '"SECRET"',
            "driver": '"openai"',
            "unknown": "true",
            "max_context_tokens": "0",
            "max_output_tokens": "-1",
            "model": '["x"]',
            "context": '"forever"',
            "name": '"x"',
            "system_prompt": '"x"',
            "permissions": '["w"]',
            "tools": '"*"',
            "deny_tools": "[1]",
            "reasoning_effort": '"invalid"',
        }.items()
    ],
    *[
        (f"{key}_{tool}.md", f'---\n{key}=["{tool}"]\n---', tool)
        for key in ("tools", "deny_tools")
        for tool in ("agent", "create_agent", "report_outcome")
    ],
]


@pytest.mark.parametrize("filename,text,cause", INVALID)
def test_invalid_definition_names_file_and_cause(tmp_path, filename, text, cause):
    with pytest.raises(ValueError) as error:
        read(tmp_path, text, filename)
    assert filename in str(error.value)
    assert cause in str(error.value).removeprefix(filename)
    assert "SECRET" not in str(error.value)


def test_render_round_trip(tmp_path):
    for original in [
        AgentDefinition(name="A-b_9", system_prompt="---\nΩ\n---\nend"),
        AgentDefinition(name="A-b_9"),
        AgentDefinition(name="A-b_9", tools=[], think=False, max_iterations=0),
        AgentDefinition(name="A-b_9", reasoning_effort="default"),
        AgentDefinition(name="A-b_9", description='a "quote"', reasoning_effort="high"),
        read(tmp_path, FULL),
    ]:
        text = original.render()
        assert text.startswith("---\n") and "\n---\n" in text
        restored = read(tmp_path, text)
        assert restored == original
        assert restored.overrides() == original.overrides()


def test_agent_definition_is_frozen():
    from pydantic import ValidationError

    item = AgentDefinition(name="reviewer")
    with pytest.raises(ValidationError, match="frozen"):
        item.name = "changed"


BAD_TOML = '---\ndescription="Review"\nprovider="local"\nmodel = qwen4-35b-a3b\n---\nPRIVATE'


@pytest.mark.parametrize(
    "text,line",
    [(BAD_TOML, 4), (BAD_TOML.replace("\n", "\r\n"), 4), ("---\nmodel=[\n---", 2)],
)
def test_bad_toml_file_position(tmp_path, text, line):
    with pytest.raises(ValueError) as exc:
        read(tmp_path, text, "bad.md")
    message = str(exc.value)
    assert "bad.md" in message and f"line {line}" in message
    assert "Invalid value" in message and "PRIVATE" not in message
