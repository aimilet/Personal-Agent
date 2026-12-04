"""定义隔离的编码任务与独立验收预期；不读取用户项目，也不把答案写入模型提示。"""

from dataclasses import dataclass, field


@dataclass(frozen=True)
class EvaluationCase:
    """一个案例可包含连续用户轮次，程序验收与能力覆盖分别记录。"""

    name: str
    description: str
    files: dict[str, str]
    tasks: tuple[str, ...]
    checks: tuple[str, ...]
    expected: tuple[object, ...]
    protected_files: tuple[str, ...] = ()
    coverage: dict[str, int] = field(default_factory=dict)
    context: dict = field(default_factory=dict)


def cases() -> dict[str, EvaluationCase]:
    """固定任务可跨模型和协议重复，压力案例显式要求分段阅读与一次计划调整。"""
    followup = EvaluationCase("followup", "连续两轮修改，同一上下文保持前一轮行为", {
        "ledger.py": '"""汇总数字；后续任务继续在本文件扩展接口。"""\n\ndef total(values):\n    """计算总和。"""\n    return sum(values) - 1\n',
        "test_ledger.py": '"""保留既有总和行为测试。"""\nimport unittest\nfrom ledger import total\n\nclass Totals(unittest.TestCase):\n    def test_total(self):\n        self.assertEqual(total([1, 2, 3]), 6)\n        self.assertEqual(total([]), 0)\n        self.assertEqual(total([0.25, 1.5]), 1.75)\n',
    }, (
        "修复 ledger.py 的 total(values)，支持整数、小数和空列表的求和。只修改 ledger.py，保留 test_ledger.py，运行现有测试后交付。",
        "继续在刚才的 ledger.py 增加 describe(values)，返回 count、total、mean 三个键。空列表 mean 为 0，保持上一轮 total 的行为；只修改 ledger.py，实际运行检查后交付。",
    ), (
        "import json, ledger; print(json.dumps([ledger.total([]), ledger.total([1,2,3]), ledger.total([0.25,1.5])]))",
        "import json, ledger; print(json.dumps([ledger.describe([]), ledger.describe([2,4,6]), ledger.total([0.25,1.5])]))",
    ), ([0, 6, 1.75], [{"count": 0, "total": 0, "mean": 0}, {"count": 3, "total": 12, "mean": 4}, 1.75]),
        protected_files=("test_ledger.py",), coverage={"completed_turns": 2})
    files, expected = {}, {}
    for index in range(1, 7):
        key, value = f"rule_{index}", f"K-{731 + index * 37}"
        expected[key] = value
        paragraphs = "".join(f"记录 {row:03d}：该段是背景材料，最终映射以本文件末尾的 require_key 和 require_value 为准。\n" for row in range(38))
        files[f"specs/part{index}.md"] = f"# 第 {index} 份规格\n\n{paragraphs}\nrequire_key: {key}\nrequire_value: {value}\n"
    context = EvaluationCase("context", "分段阅读、反复压缩与计划调整后的事实保留", files, (
        "完成一次上下文压力编码任务：用 read_file 逐个分段读完 specs/part1.md 到 part6.md，每次 limit 不超过 2000，按 next_offset 继续。"
        "从各文件末尾提取 require_key 和 require_value，写入 manifest.json（一个键值映射）。不得修改规格文件。"
        "先计划处理前三份与最终交付；完成前三份后用 update_plan 加入剩余三份，保留已有完成步骤和含义。"
        "最终必须汇总六份并实际检查生成的 JSON。压缩后可按引用补读，不能猜测值。",
    ), ("import json; print(json.dumps(json.load(open('manifest.json')), sort_keys=True))",),
        (expected,), protected_files=tuple(files), coverage={"compactions": 2, "replans": 1},
        context={"max_messages": 18, "target_ratio": 0.7, "trigger_ratio": 0.9, "summary_max_bytes": 2048})
    agents = EvaluationCase("agents", "两个子代理分别修改独立文件，主代理统一验收", {
        "left.py": '"""左侧算术接口，独立于 right 模块。"""\n\ndef add(a, b):\n    """返回两数之和。"""\n    return a - b\n',
        "right.py": '"""右侧算术接口，独立于 left 模块。"""\n\ndef multiply(a, b):\n    """返回两数之积。"""\n    return a + b\n',
    }, (
        "请调用 spawn_agents 分派两名子代理：一名只修改 left.py，修复 add；另一名只修改 right.py，修复 multiply。"
        "分派提示必须写明各自文件范围、不得编辑另一个文件，以及正数/负数/零的完成检查。"
        "子代理使用 write_file、edit_file 或 apply_patch 修改文件，命令只用于验证。"
        "你负责等待报告并对两个模块一起运行验证，完成后交付。使用共享工作区，不需要新建整合代理。",
    ), ("import json, left, right; print(json.dumps([left.add(3,2),left.add(-3,2),left.add(0,0),right.multiply(3,2),right.multiply(-3,2),right.multiply(0,7)]))",),
        ([5, -1, 0, 6, -6, 0],), coverage={"completed_agents": 2, "file_tool_editors": 2, "overlapping_files": 0})
    return {item.name: item for item in (followup, context, agents)}


def catalog() -> list[dict]:
    """只展示场景和预算相关信息，不初始化目录或调用配置服务。"""
    return [{"name": item.name, "description": item.description, "turns": len(item.tasks),
             "coverage": item.coverage} for item in cases().values()]
