"""
Tests for Gemini tool schema conversion (preserving parameter types, enums,
nested objects/arrays, nullable/anyOf) and structured tool_calls/tool message conversion.
"""
from google.genai import types


def test_gemini_converts_all_registry_tool_schemas_preserving_types():
    from app.agent.llm_client import _GeminiClient
    from app.tools.registry import get_all_schemas

    client = _GeminiClient()
    tools = client._convert_tools(get_all_schemas())
    assert len(tools) == 1
    decls = {fd.name: fd for fd in tools[0].function_declarations}

    # list_files.max_depth must be INTEGER (not STRING!)
    lf_props = decls["list_files"].parameters.properties
    assert lf_props["directory"].type == types.Type.STRING
    assert lf_props["max_depth"].type == types.Type.INTEGER

    # search_files.case_sensitive must be BOOLEAN, max_results must be INTEGER
    sf_props = decls["search_files"].parameters.properties
    assert sf_props["case_sensitive"].type == types.Type.BOOLEAN
    assert sf_props["max_results"].type == types.Type.INTEGER

    # run_command.timeout must be INTEGER
    rc_props = decls["run_command"].parameters.properties
    assert rc_props["timeout"].type == types.Type.INTEGER

    # finish_task.task_status must keep enum
    ft_props = decls["finish_task"].parameters.properties
    assert ft_props["task_status"].type == types.Type.STRING
    assert ft_props["task_status"].enum == ["completed", "failed"]


def test_gemini_converts_nested_arrays_objects_and_anyof():
    from app.agent.llm_client import _GeminiClient

    schema = [
        {
            "type": "function",
            "function": {
                "name": "complex_tool",
                "description": "Test nested types",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "tags": {"type": "array", "items": {"type": "string"}},
                        "score": {"type": "number", "minimum": 0.0, "maximum": 1.0},
                        "opt_count": {"anyOf": [{"type": "integer"}, {"type": "null"}], "description": "Optional int"},
                        "meta": {
                            "type": "object",
                            "properties": {"enabled": {"type": "boolean"}},
                            "required": ["enabled"],
                        },
                    },
                    "required": ["tags", "score"],
                },
            },
        }
    ]
    tools = _GeminiClient()._convert_tools(schema)
    params = tools[0].function_declarations[0].parameters
    assert params.type == types.Type.OBJECT
    assert params.required == ["tags", "score"]
    assert params.properties["tags"].type == types.Type.ARRAY
    assert params.properties["tags"].items.type == types.Type.STRING
    assert params.properties["score"].type == types.Type.NUMBER
    assert params.properties["opt_count"].type == types.Type.INTEGER
    assert params.properties["opt_count"].nullable is True
    assert params.properties["meta"].type == types.Type.OBJECT
    assert params.properties["meta"].properties["enabled"].type == types.Type.BOOLEAN


def test_gemini_converts_assistant_tool_calls_and_tool_responses():
    from app.agent.llm_client import _GeminiClient

    msgs = [
        {"role": "system", "content": "Sys 1"},
        {"role": "system", "content": "Sys 2"},
        {"role": "user", "content": "List files"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": "tc1", "type": "function", "function": {"name": "list_files", "arguments": '{"max_depth": 2}'}}
            ],
        },
        {"role": "tool", "tool_call_id": "tc1", "name": "list_files", "content": '{"total_shown": 3}'},
    ]
    sys_inst, contents = _GeminiClient()._convert_messages(msgs)
    assert "Sys 1" in sys_inst and "Sys 2" in sys_inst
    assert len(contents) == 3  # user, model(function_call), user(function_response)
    assert contents[1].role == "model"
    assert contents[1].parts[0].function_call.name == "list_files"
    assert contents[1].parts[0].function_call.args == {"max_depth": 2}
    assert contents[1].parts[0].thought_signature == b"skip_thought_signature_validator"
    assert contents[2].role == "user"
    assert contents[2].parts[0].function_response.name == "list_files"
    assert contents[2].parts[0].function_response.response == {"total_shown": 3}


def test_gemini_preserves_thought_signature_roundtrip_and_sanitizes_for_openai():
    import base64
    from app.agent.context import AgentContext
    from app.agent.llm_client import _GeminiClient

    ctx = AgentContext("Sys")
    sig_b64 = base64.b64encode(b"sig-123").decode("ascii")
    ctx.add_assistant(
        None,
        [{"id": "g1", "name": "read_file", "arguments": {"path": "a.py"}, "thought_signature": sig_b64}],
    )
    # OpenAI/Groq sanitized messages must NOT leak _thought_signature
    api_msgs = ctx.get_messages()
    assert "_thought_signature" not in api_msgs[1]["tool_calls"][0]

    # Raw context messages passed to Gemini must preserve the decoded thought_signature bytes
    _, contents = _GeminiClient()._convert_messages(ctx.messages)
    assert contents[0].parts[0].thought_signature == b"sig-123"
