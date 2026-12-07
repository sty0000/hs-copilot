import asyncio

from app.llm import AsyncDAG, DAGNode, LLMRequest, LLMRouter


def test_dag_runs_dependencies_and_mock_router():
    async def first(ctx):
        return {"value": 2}
    async def second(ctx):
        return ctx["first"]["value"] + 3
    async def run():
        dag = AsyncDAG([DAGNode("first", first), DAGNode("second", second, ("first",))])
        result = await dag.run()
        response = await LLMRouter().complete(LLMRequest("test", enable_thinking=True, reasoning_budget=256))
        return result, response
    result, response = asyncio.run(run())
    assert result["second"] == 5
    assert response["thinking"] is True
    assert response["reasoning_budget"] == 256
