"""Optional SDK worker. Run in a separate isolated interpreter in the staging directory."""

import asyncio
import json
import sys


async def main():
    from google.antigravity import Agent, LocalAgentConfig
    from google.antigravity.hooks import policy

    request = json.load(sys.stdin)
    options = {"model": request["model"]} if request["model"] else {}
    tools = ["list_directory", "search_directory", "find_file", "view_file", "finish"]
    if request["writable"]:
        tools.extend(["create_file", "edit_file"])
    mode = "Edit only the assigned files." if request["writable"] else "Inspect only. Do not edit files."
    config = LocalAgentConfig(system_instructions=mode + " Respond only with JSON matching: " + request["schema"],
                              policies=[policy.deny_all(), *(policy.allow(name) for name in tools)], **options)
    async with Agent(config) as agent:
        response = await agent.chat(request["prompt"])
        print(json.dumps({"type": "result", "response": await response.text()}))


if __name__ == "__main__":
    asyncio.run(main())
