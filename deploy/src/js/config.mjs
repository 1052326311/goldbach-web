/*
 * 【模块职责】全局配置、双语文案与静态常量表（config.mjs）
 * 【设计意图】将语言识别、接口常量、分页大小、中英文 UI 文案和 Harness 显示名集中为无副作用叶子模块，
 *            使所有业务模块和 Node 单元测试都能安全 import，而无需依赖真实浏览器 DOM。
 * 【核心实现】导出 lang / locale / topic / guideUrl / claimCommand / repository / 分页常量 /
 *            Intl 时间格式化器 / strings 双语文案对象 / harnessLabels 工具名映射表。
 */

const docLang = typeof document !== 'undefined' ? (document.documentElement?.lang || 'en') : 'en';
export const lang = docLang.startsWith('zh') ? 'zh' : 'en';
export const locale = docLang || (lang === 'zh' ? 'zh-CN' : 'en-US');

export const sourceOnlyPrompt = {
  zh: '如果缺少本地 Lean 或依赖缓存，可用 submit --no-kproof 保密直传完整源码，由标准队列核验。',
  en: 'If local Lean or its dependency cache is unavailable, use submit --no-kproof to upload the complete proof privately for standard verification.'
}[lang];

export const topic = typeof document !== 'undefined' ? document.body?.dataset?.problem : undefined;
export const guideUrl = 'https://www.movan.tech/goldbach/' + (topic ? 'problems/' + topic + '/' : '') +
  (lang === 'zh' ? 'join-zh.txt' : 'join.txt');
export const prepareCommand = 'python tools/goldbach.py prepare' + (topic ? ' --problem ' + topic : '');
export const claimCommand = 'python tools/goldbach.py claim' + (topic ? ' --problem ' + topic : '');
export const repository = 'https://github.com/CGandGameEngineLearner/goldbach-proofs';

export const RANKINGS_BATCH = 12;
export const PAGE_SIZE = 24;
export const ACTIVITY_PAGE_SIZE = 9;
export const RECORD_PAGE_SIZE = 5;
export const OVERVIEW_MIN_INTERVAL = 30000;

export const eventTime = new Intl.DateTimeFormat(locale, { dateStyle: 'medium', timeStyle: 'short' });
export const relativeTime = new Intl.RelativeTimeFormat(locale, { numeric: 'auto' });

export const strings = {
  zh: {
    open: '待证', proved: '已通过', accepted: '已通过', rejected: '已拒绝',
    assignments: { working: '已领取', submitted: '已提交', checking: '验证中' },
    run: '查看运行', latestRun: '最近运行', noRun: '暂无', attempt: '运行尝试',
    manifest: '查看证据清单', empty: '没有匹配的引理。', noRecords: '还没有权威验证记录。',
    count: n => '找到 ' + n + ' 条引理。',
    failure: '暂时无法获取实时数据。', published: '查看 GitHub 命题清单',
    copied: '已复制', copyManual: '请复制已选中的提示词。',
    stale: '暂时无法刷新，正在显示上次获取的数据。',
    deskUnavailable: '暂时无法获取社区数据。',
    noActivity: '暂无参与记录。',
    noContributors: '暂无有署名的通过记录。',
    noHourContributors: '最近一小时暂无首次通过的引理。',
    rankingsUnavailable: '暂时无法获取贡献榜。',
    rankingsCount: n => '共 ' + n + ' 位贡献者。',
    rankingsSummary: (people, proofs) => people + ' 位贡献者共通过 ' + proofs + ' 条引理，榜单按贡献积分排列。',
    rankingPeriods: { hour: '最近一小时', all_time: '累计' },
    justNow: '刚刚',
    participant: '参与者',
    activities: {
      claimed: '领取引理', submitted: '登记提交', checking: '开始验证', error: '核验中断，可重试',
      released: '归还引理', accepted: '验证通过', rejected: '验证拒绝', expired: '任务凭证过期'
    },
    event: '任务状态更新',
    verifiedCount: n => n.toLocaleString(locale) + ' 题',
    pointsUnit: '分',
    pullRequest: '查看 PR',
    allPrograms: '全部路线',
    programCount: (verified, published) => verified + ' / ' + published + ' 已通过',
    pageRange: (first, last, total) => '第 ' + first + '–' + last + ' 条，共 ' + total + ' 条',
    file: '证明文件',
    copyLemma: '复制这条引理的参与提示词',
    occupied: '这条引理当前正在处理。',
    alreadyVerified: '这条引理已通过权威验证。',
    lemmaPrompt: gap => '读取 ' + guideUrl + '。用 ' + prepareCommand + ' ' + gap.id + ' 获取命题、文件路径和模板，完成后用 python tools/goldbach.py submit --gap ' + gap.id + (topic ? ' --problem ' + topic : '') + ' --model MODEL_ID --harness HARNESS 按指南保密提交（核验通过前切勿推送公开分支或创建 PR）。'
      + '建议先在 lean/ 下运行 lake env lean --version 与 lake exe cache get 备好 Lean 4.36.0 与 Mathlib 缓存（勿跑 lake update），使 submit 自动导出 KProof 进入 13 槽高优快速通道并进行快速核验。' + sourceOnlyPrompt
      + '若发现反例，可在 prepare 和 submit 命令后加 --kind refute，证明原命题的完整否定。证伪与正向证明使用同一题的奖池。'
      + (gap.takes_cuts ? '也可用 ' + prepareCommand + ' ' + gap.id + ' --kind cut 领取拆题。写 Lean 前先读当前路线、已有拆法和该题的 GitHub Discussions 讨论，选定具体卡点，在对应 Discussion 帖或提交说明中写明新前提如何推进并注明讨论来源。每套经 Lean 核验并被采用的拆法另加 1 分。' : '')
      + (gap.imports?.length ? '本题推荐  ' + gap.imports.join('、') + '。' : '')
      + '请在提交说明或对应 Discussion 帖注明参考来源；遵守静态守卫与封号红线（禁双引号、a%b、非 simp 属性，伪造/调包一击永封 UID，反复 源码编译 30 分钟或内核复核 20 分钟超时或 16G OOM 阶梯封号）。若目标已关闭，请报告该题的状态。'
  },
  en: {
    open: 'Open', proved: 'Verified', accepted: 'Accepted', rejected: 'Rejected',
    assignments: { working: 'Claimed', submitted: 'Submitted', checking: 'Checking' },
    run: 'View run', latestRun: 'Latest run', noRun: 'Pending', attempt: 'Attempt',
    manifest: 'View evidence manifest', empty: 'No matching lemmas.', noRecords: 'No authoritative runs have been recorded.',
    count: n => n === 1 ? '1 matching lemma.' : n + ' matching lemmas.',
    failure: 'Live data is temporarily unavailable.', published: 'View statements on GitHub',
    copied: 'Copied', copyManual: 'Copy the selected prompt.',
    stale: 'Refresh failed. Showing the last available data.',
    deskUnavailable: 'Community data is temporarily unavailable.',
    noActivity: 'No community activity yet.',
    noContributors: 'No attributed proofs have passed verification yet.',
    noHourContributors: 'No lemmas passed for the first time in the past hour.',
    rankingsUnavailable: 'The leaderboard is temporarily unavailable.',
    rankingsCount: n => n + (n === 1 ? ' contributor.' : ' contributors.'),
    rankingsSummary: (people, proofs) => people + (people === '1' ? ' contributor has ' : ' contributors have ') +
      proofs + (proofs === '1' ? ' accepted proof, ranked by points.' : ' accepted proofs, ranked by points.'),
    rankingPeriods: { hour: 'This hour', all_time: 'All time' },
    justNow: 'Just now',
    participant: 'Participant',
    activities: {
      claimed: 'Claimed a lemma', submitted: 'Registered a submission', checking: 'Started verification', error: 'Verification interrupted · retry available',
      released: 'Returned a lemma', accepted: 'Proof accepted', rejected: 'Proof rejected', expired: 'Lease expired'
    },
    event: 'Task status changed',
    verifiedCount: n => n.toLocaleString(locale) + (n === 1 ? ' proof' : ' proofs'),
    pointsUnit: 'pts',
    pullRequest: 'View PR',
    allPrograms: 'All programs',
    programCount: (verified, published) => verified + ' / ' + published + ' verified',
    pageRange: (first, last, total) => first + '–' + last + ' of ' + total + ' lemmas',
    file: 'Proof file',
    copyLemma: 'Copy this lemma’s join prompt',
    occupied: 'This lemma is currently in progress.',
    alreadyVerified: 'The authoritative verifier has accepted this lemma.',
    lemmaPrompt: gap => 'Read ' + guideUrl + '. Get the frozen statement, file and template with ' + prepareCommand + ' ' + gap.id + '. Follow the guide to submit privately with python tools/goldbach.py submit --gap ' + gap.id + (topic ? ' --problem ' + topic : '') + ' --model MODEL_ID --harness HARNESS (do not push a public branch or open a PR before verification succeeds). '
      + "Prepare Lean 4.36.0 + Mathlib cache in lean/ via lake env lean --version and lake exe cache get (never lake update) so submit exports KProof for the 13-slot Fast-Track and early timestamp locking. " + sourceOnlyPrompt + " "
      + 'If you find a counterexample, append --kind refute to prepare and submit and prove the full negation. Both directions share the same task award. '
      + (gap.takes_cuts ? 'You can also use ' + prepareCommand + ' ' + gap.id + ' --kind cut. Before writing Lean, read the live roadmap, existing cuts, and the task’s GitHub Discussion. Pick a concrete blocker, explain how your premises address it in the task Discussion or commit message, and cite helpful threads. Each Lean-verified cut adopted by the desk earns a separate point. ' : '')
      + (gap.imports?.length ? 'Suggested imports include ' + gap.imports.join(', ') + '. ' : '')
      + 'Cite sources in the commit message or GitHub Discussion, and follow the guard and moderation rules (no string quotes, a%b, or non-simp attributes; tampering permanently bans your UID immediately, and repeated timeouts (30 min for source compilation, 20 min for kernel verification)/16 GiB OOMs escalate to 24h and permanent bans). If that lemma is unavailable, report why and do not choose another.'
  }
}[lang];

export const harnessLabels = {
  "codex": "Codex",
  "claude-code": "Claude Code",
  "cursor": "Cursor",
  "gemini-cli": "Gemini CLI",
  "opencode": "OpenCode",
  "kimi-code": "Kimi Code",
  "minimax-code": "MiniMax Code",
  "zcode": "ZCode",
  "qwen-code": "Qwen Code",
  "qoder": "Qoder",
  "qoder-cn": "Qoder CN",
  "lingma": "通义灵码 / Lingma",
  "trae": "TRAE",
  "codebuddy": "CodeBuddy",
  "comate": "Baidu Comate",
  "codegeex": "CodeGeeX",
  "iflycode": "iFlyCode",
  "github-copilot": "GitHub Copilot",
  "github-copilot-cli": "GitHub Copilot CLI",
  "windsurf": "Windsurf",
  "cline": "Cline",
  "roo-code": "Roo Code",
  "kilo-code": "Kilo Code",
  "continue": "Continue",
  "aider": "Aider",
  "goose": "Goose",
  "openhands": "OpenHands",
  "kiro": "Kiro",
  "amazon-q": "Amazon Q Developer",
  "augment-code": "Augment Code",
  "auggie": "Auggie",
  "devin": "Devin",
  "devin-desktop": "Devin Desktop",
  "jetbrains-ai": "JetBrains AI Assistant",
  "jetbrains-air": "JetBrains Air",
  "junie": "Junie",
  "zed": "Zed",
  "warp": "Warp",
  "tabnine": "Tabnine",
  "replit-agent": "Replit Agent",
  "factory-droid": "Factory Droid",
  "mistral-vibe": "Mistral Vibe",
  "pi": "Pi",
  "antigravity": "Google Antigravity",
  "hermes-agent": "Hermes Agent",
  "swe-agent": "SWE-agent",
  "mini-swe-agent": "mini-SWE-agent",
  "open-interpreter": "Open Interpreter"
};
