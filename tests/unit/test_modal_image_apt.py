"""Guardrail for the apt packages baked into the Modal deployment image."""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
DEPLOY = REPO_ROOT / "deploy.py"


def _apt_packages() -> list[str]:
    tree = ast.parse(DEPLOY.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "apt_install"
        ):
            return [
                arg.value
                for arg in node.args
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
            ]
    raise AssertionError("deploy.py must declare apt_install packages")


def test_deploy_image_uses_debian_13_compatible_gl_package():
    packages = _apt_packages()
    # libgl1-mesa-glx was removed in Debian 13 (trixie); libgl1 provides libGL.so.1.
    assert "libgl1-mesa-glx" not in packages
    assert "libgl1" in packages


def test_local_app_dir_is_copied_before_subsequent_build_steps():
    tree = ast.parse(DEPLOY.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_local_dir"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == "."
        ):
            copy_kwarg = next((kw for kw in node.keywords if kw.arg == "copy"), None)
            assert copy_kwarg is not None
            assert isinstance(copy_kwarg.value, ast.Constant)
            assert copy_kwarg.value.value is True
            return
    raise AssertionError("deploy.py must include add_local_dir('.', '/app')")


def test_deploy_secret_list_has_constant_dependency_count():
    tree = ast.parse(DEPLOY.read_text(encoding="utf-8"))
    is_from_dict = lambda node: (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "from_dict"
    )
    assert any(is_from_dict(node) for node in ast.walk(tree)), (
        "host env overrides must remain available for GCP Vertex AI credentials"
    )
    conditional_overrides = [
        node
        for node in tree.body
        if isinstance(node, ast.If) and any(is_from_dict(n) for n in ast.walk(node))
    ]
    assert not conditional_overrides, (
        "Conditional Secret.from_dict makes local and container dependency counts diverge"
    )


PROJECT_PACKAGES = {
    "config",
    "utils",
    "routers",
    "llm",
    "conversation",
    "payments",
    "rag",
    "schemas",
    "security",
    "voice",
}


def test_app_dir_is_the_container_checkout_root():
    tree = ast.parse(DEPLOY.read_text(encoding="utf-8"))
    app_dir = next(
        (
            node.value.value
            for node in tree.body
            if isinstance(node, ast.Assign)
            and any(
                isinstance(target, ast.Name) and target.id == "APP_DIR"
                for target in node.targets
            )
            and isinstance(node.value, ast.Constant)
        ),
        None,
    )
    assert app_dir == "/app"


def test_serve_maya_imports_project_modules_through_src_namespace():
    tree = ast.parse(DEPLOY.read_text(encoding="utf-8"))
    serve = next(
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "serve_maya"
    )
    flat_imports = [
        (node.lineno, node.module)
        for node in ast.walk(serve)
        if isinstance(node, ast.ImportFrom)
        and node.module
        and node.module.split(".")[0] in PROJECT_PACKAGES
    ]
    assert not flat_imports, f"project imports must be src.* namespaced: {flat_imports}"
    bootstraps_app_dir = any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "insert"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "path"
        and isinstance(node.func.value.value, ast.Name)
        and node.func.value.value.id == "sys"
        and len(node.args) == 2
        and isinstance(node.args[0], ast.Constant)
        and node.args[0].value == 0
        and isinstance(node.args[1], ast.Name)
        and node.args[1].id == "APP_DIR"
        for node in ast.walk(serve)
    )
    assert bootstraps_app_dir, "serve_maya must insert APP_DIR at sys.path[0]"
