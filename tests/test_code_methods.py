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
