import textwrap

import pytest

from knowledgeforge.config import KnowledgeForgeConfig
from knowledgeforge.ingestion.code import CodeParser


def test_python_class_methods_keep_context_and_source_lines(tmp_path):
    path = tmp_path / "placer.py"
    path.write_text(textwrap.dedent('''\
        def unchanged():
            return 7

        class Placer:
            """Orchestrates placement."""
            def plain(self):
                return 1

            @classmethod
            async def _job_store_off_loop(cls):
                return await asyncio.to_thread(cls.call_store)

            class Inner:
                def run(self):
                    return 2
        '''))
    chunks = CodeParser(KnowledgeForgeConfig(data_dir=str(tmp_path))).parse_file(str(path), "example")
    methods = {chunk.symbol_name: chunk for chunk in chunks if chunk.chunk_type == "method"}

    assert set(methods) == {"Placer.plain", "Placer._job_store_off_loop", "Placer.Inner.run"}
    assert methods["Placer.plain"].content.startswith("class Placer:\n")
    async_method = methods["Placer._job_store_off_loop"]
    assert async_method.content.startswith("class Placer:\n@classmethod\n")
    assert "async def _job_store_off_loop" in async_method.content
    assert "asyncio.to_thread" in async_method.content
    assert async_method.start_line == 9
    assert methods["Placer.Inner.run"].content.startswith("class Placer.Inner:\n")
    assert any(chunk.chunk_type == "class" and chunk.symbol_name == "Placer" for chunk in chunks)
    assert next(chunk.content for chunk in chunks if chunk.symbol_name == "unchanged") == "def unchanged():\n    return 7"


@pytest.mark.parametrize(("filename", "source", "symbol", "header"), [
    ("example.js", "export class Demo { execute() { return 1; } }", "Demo.execute", "class Demo\n"),
    ("example.ts", "export class Demo { execute(): number { return 1; } }", "Demo.execute", "class Demo\n"),
    ("example.go", "package demo\nfunc (g *Governor) applyFlags() {}", "Governor.applyFlags", "// Receiver: *Governor\n"),
    ("example.rs", "impl<T> Demo<T> { fn execute(&self) {} }", "Demo<T>.execute", "impl Demo<T>\n"),
])
def test_methods_in_other_supported_grammars(tmp_path, filename, source, symbol, header):
    path = tmp_path / filename
    path.write_text(source)
    chunks = CodeParser(KnowledgeForgeConfig(data_dir=str(tmp_path))).parse_file(str(path), "example")

    methods = [chunk for chunk in chunks if chunk.chunk_type == "method"]
    assert len(methods) == 1
    assert methods[0].symbol_name == symbol
    assert methods[0].content.startswith(header)


def test_long_method_repeats_context_without_shifting_source_lines(tmp_path):
    path = tmp_path / "long.py"
    source = "class Long:\n    def run(self):\n"
    source += "".join(f"        value_{index} = {index} + 1\n" for index in range(200))
    path.write_text(source)
    chunks = CodeParser(KnowledgeForgeConfig(data_dir=str(tmp_path))).parse_file(str(path), "example")

    methods = [chunk for chunk in chunks if chunk.chunk_type == "method"]
    assert len(methods) > 1
    assert all(chunk.content.startswith("class Long:\n") for chunk in methods)
    assert methods[0].start_line == 2
    assert all(a.start_line < b.start_line for a, b in zip(methods, methods[1:]))


def test_csharp_methods_in_block_and_file_scoped_namespaces(tmp_path):
    parser = CodeParser(KnowledgeForgeConfig(data_dir=str(tmp_path)))
    block = tmp_path / "Block.cs"
    block.write_text("""
namespace Example {
    class Runner { public async Task Run() { await Task.Yield(); } }
    struct Worker { public void Work() {} }
    record State(int Count) { private int Next() => Count + 1; }
    interface IWorker { void Stop(); }
}
""")
    scoped = tmp_path / "Scoped.cs"
    scoped.write_text("namespace Example; class Outer { class Inner { void Read() {} } }")
    chunks = [*parser.parse_file(str(block), "example"), *parser.parse_file(str(scoped), "example")]
    methods = {chunk.symbol_name: chunk for chunk in chunks if chunk.chunk_type == "method"}
    assert set(methods) == {"Runner.Run", "Worker.Work", "State.Next", "IWorker.Stop", "Outer.Inner.Read"}
    assert methods["Runner.Run"].content.startswith("class Runner\n")
    assert methods["Outer.Inner.Read"].content.startswith("class Outer.Inner\n")
    assert methods["Runner.Run"].start_line == 3


def test_kotlin_members_and_top_level_functions(tmp_path):
    path = tmp_path / "Runner.kt"
    path.write_text("""package example
class Runner {
    suspend fun run(): Int = 1
    companion object {
        fun create() = Runner()
    }
    object Inner {
        fun read() = 2
    }
}
object Singleton {
    fun call() {}
}
fun top() = 3
""")
    chunks = CodeParser(KnowledgeForgeConfig(data_dir=str(tmp_path))).parse_file(str(path), "example")
    methods = {chunk.symbol_name: chunk for chunk in chunks if chunk.chunk_type == "method"}
    assert set(methods) == {"Runner.run", "Runner.Companion.create", "Runner.Inner.read", "Singleton.call"}
    assert methods["Runner.run"].content.startswith("class Runner\nsuspend fun run()")
    assert methods["Runner.run"].start_line == 3
    assert next(chunk for chunk in chunks if chunk.symbol_name == "top").chunk_type == "function"


def test_managed_test_paths_are_excluded(tmp_path):
    from knowledgeforge.ingestion.path_rules import is_excluded_code_test

    patterns = KnowledgeForgeConfig(data_dir=str(tmp_path)).code_test_patterns
    for name in ("tests/Foo.cs", "src/App.Tests/Foo.cs", "app/src/test/Foo.kt",
                 "app/src/androidTest/Foo.kt"):
        assert is_excluded_code_test(tmp_path / name, tmp_path, patterns)
    for name in ("src/App/Foo.cs", "src/Contest/Foo.cs", "app/src/main/Foo.kt"):
        assert not is_excluded_code_test(tmp_path / name, tmp_path, patterns)
