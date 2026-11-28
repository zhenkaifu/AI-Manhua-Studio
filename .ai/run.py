import json
import subprocess
import sys
from pathlib import Path

SPEC_FILE = Path(".ai/SPEC.md")
TASKS_FILE = Path(".ai/tasks.json")
MAX_RETRIES = 3

def sh(cmd, shell=False):
    res = subprocess.run(cmd, shell=shell, capture_output=True, text=True)
    out = (res.stdout + "\n" + res.stderr).strip()
    return res.returncode, out[-4000:]

def extract_json(text: str):
    for open_c, close_c in [("[", "]"), ("{", "}")]:
        s, e = text.find(open_c), text.rfind(close_c)
        if s != -1 and e > s:
            return json.loads(text[s:e+1])
    raise ValueError(f"未能解析出 JSON：\n{text[:500]}")

def l1_spec(goal: str):
    """【L1 Antigravity CLI】制定顶层技术方案与硬性规范 -> .ai/SPEC.md"""
    prompt = f"""你是项目总管（L1 决策层），负责顶层架构与工程规范决策。
当前仓库目录与现有文件请结合项目实际情况分析，围绕以下目标输出一份清晰的规格书：
目标：{goal}

必须包含：
1. 核心架构与模块划分
2. 编码规范与边界禁区（严禁修改 .ai/ 目录、严禁删改已有测试凑通过）
3. 统一的本地测试/校验命令（如 pytest / npm test）"""
    code, out = sh(["agy", "-p", prompt])
    if code != 0 or not out:
        sys.exit(f"[L1 Antigravity] 生成规格书失败：\n{out}")
    SPEC_FILE.write_text(out, encoding="utf-8")
    print(f"[L1 Antigravity] 已生成 {SPEC_FILE}，请审阅后执行：python3 .ai/run.py plan \"具体任务范围\"")

def l2_plan(scope_goal: str):
    """【L2 Kimi Code CLI】根据 L1 规格书拆解子任务 -> .ai/tasks.json"""
    if not SPEC_FILE.exists():
        sys.exit("缺少 .ai/SPEC.md，请先运行：python3 .ai/run.py spec \"项目目标\"")
    spec = SPEC_FILE.read_text(encoding="utf-8")
    prompt = f"""你是项目产品经理兼 Tech Lead（L2 管理层）。
严格依据以下 L1 规格书：
{spec}

当前阶段目标：{scope_goal}

请拆解为 2~6 个粒度小、可独立验证的子任务。
只输出合法 JSON 数组，不要 Markdown 代码块标记，字段严格如下：
[{{"id":"T1","title":"任务标题","criteria":"明确验收标准","files":["允许修改的文件"],"verify_cmd":"测试命令","status":"todo","retries":0}}]"""
    code, out = sh(["kimi", "-p", prompt])
    if code != 0:
        sys.exit(f"[L2 Kimi] 拆解任务失败：\n{out}")
    tasks = extract_json(out)
    TASKS_FILE.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[L2 Kimi] 已生成 {len(tasks)} 个任务到 {TASKS_FILE}，请核对后执行：python3 .ai/run.py exec")

def l3_deepseek_code(task: dict, feedback: str | None):
    """【L3 DeepSeek CLI】在当前工作区隔离修改代码并跑验证"""
    spec = SPEC_FILE.read_text(encoding="utf-8") if SPEC_FILE.exists() else ""
    prompt = f"""你是执行开发工程师（L3 执行层）。请直接修改代码完成任务。
顶层规范：
{spec}

任务编号：{task['id']}
任务标题：{task['title']}
验收标准：{task['criteria']}
允许修改的文件（严禁改动其他文件）：{task['files']}
建议验证命令：{task['verify_cmd']}"""
    if feedback:
        prompt += f"\n上轮未通过，请针对以下问题精准修复：\n{feedback}"

    cmd = [
        "deepseek",
        "--workspace", ".",
        "--no-global",
        "--max-steps", "40",
        "--prompt", prompt,
    ]
    code, out = sh(cmd)
    if code != 0:
        print(f"  [L3 DeepSeek 退出码 {code}] {out[-500:]}")

def l2_review(task: dict, diff_text: str) -> tuple[bool, str]:
    """【L2 Kimi Code CLI】对照验收标准审查 git diff"""
    prompt = f"""你是严格的代码审查员与 PM（L2 管理层）。
任务：{task['title']}
验收标准：{task['criteria']}
允许修改的文件：{task['files']}
实际代码变更（git diff）：
{diff_text}

请检查是否满足验收标准、有无越界改动、明显逻辑缺陷或隐患。
只输出一行 JSON：{{"approved": true或false, "reason": "具体通过或打回理由"}}"""
    _, out = sh(["kimi", "-p", prompt])
    res = extract_json(out)
    return bool(res.get("approved")), res.get("reason", "")

def l1_escalate(task: dict, last_feedback: str):
    """【L1 Antigravity CLI】任务熔断后由 L1 给出架构级排障/调整建议"""
    spec = SPEC_FILE.read_text(encoding="utf-8") if SPEC_FILE.exists() else ""
    prompt = f"""任务 [{task['id']}] {task['title']} 在 L3 执行与 L2 审查闭环中连续失败 {MAX_RETRIES} 次已熔断。
规格书：
{spec}

最后一次失败信息：
{last_feedback}

请作为 L1 决策层给出根因分析与调整建议（例如是否需要拆分任务、调整接口或修改规范）。"""
    _, advice = sh(["agy", "-p", prompt])
    print("\n--- [L1 Antigravity 熔断建议] ---")
    print(advice)
    print("----------------------------------")

def execute_all():
    if not TASKS_FILE.exists():
        sys.exit("缺少 .ai/tasks.json，请先运行 plan 子命令。")
    tasks = json.loads(TASKS_FILE.read_text(encoding="utf-8"))

    for t in tasks:
        if t["status"] == "done":
            continue
        print(f"\n>>> 开始推进 [{t['id']}] {t['title']}")
        feedback = None

        while t["retries"] < MAX_RETRIES:
            # 1. L3 DeepSeek 执行修改
            l3_deepseek_code(t, feedback)

            # 2. 硬边界检查：禁止越界改文件
            _, changed = sh("git diff --name-only", shell=True)
            illegal = [f for f in changed.splitlines() if f and not f.startswith(".ai/") and f not in t["files"]]
            if illegal:
                sh("git checkout -- .", shell=True)
                feedback = f"越界修改了未授权文件：{illegal}，已回滚，请仅修改 {t['files']}"
                t["retries"] += 1
                continue

            # 3. 确定性测试硬校验
            code, logs = sh(t["verify_cmd"], shell=True)
            if code != 0:
                print(f"  [验证未通过] 第 {t['retries'] + 1} 次打回 L3 修复...")
                feedback = f"验证命令 `{t['verify_cmd']}` 失败：\n{logs}"
                t["retries"] += 1
                continue

            # 4. L2 Kimi 审查 Diff
            _, diff_text = sh("git diff", shell=True)
            ok, reason = l2_review(t, diff_text)
            if not ok:
                print(f"  [L2 Kimi 打回] {reason}")
                feedback = f"L2 审查未通过：{reason}"
                t["retries"] += 1
                continue

            # 5. 通过验收，提交代码
            sh(f"git add {' '.join(t['files'])}", shell=True)
            sh(f'git commit -m "feat({t["id"]}): {t["title"]}"', shell=True)
            t["status"] = "done"
            TASKS_FILE.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"<<< [{t['id']}] 验收通过并已提交！")
            break
        else:
            t["status"] = "blocked"
            TASKS_FILE.write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
            l1_escalate(t, feedback or "未知失败")
            sys.exit(f"!!! [{t['id']}] 已熔断并上报 L1，请处理后重新运行 exec !!!")

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print('用法:\n  1. L1 定规矩: python3 .ai/run.py spec "项目目标"\n  2. L2 拆任务: python3 .ai/run.py plan "阶段需求"\n  3. L3+L2 跑闭环: python3 .ai/run.py exec')
        sys.exit(0)
    cmd = sys.argv[1]
    if cmd == "spec" and len(sys.argv) >= 3:
        l1_spec(sys.argv[2])
    elif cmd == "plan" and len(sys.argv) >= 3:
        l2_plan(sys.argv[2])
    elif cmd == "exec":
        execute_all()
    else:
        sys.exit("参数不正确，请检查引号与子命令。")
