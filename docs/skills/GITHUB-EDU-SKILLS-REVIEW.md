# GitHub 上国内教育 Skill 调研（2026-12-06 夜）

> 目的：找能借进 Project Companion 的现成中文教育 Skill。
> 仓库已拉到 `references/edu-skills/`（本地副本，未纳入版本库）。

---

## 一、看了哪两个

| 仓库 | 规模 | 性质 |
|---|---|---|
| [chentao326/teacher-skill](https://github.com/chentao326/teacher-skill) | 49 文件 | **教学流程引擎**：学情诊断 → 分级教学 → 纠错 → 复习（艾宾浩斯） |
| [hezkvectory/hermes-edu-skills](https://github.com/hezkvectory/hermes-edu-skills) | 187 文件 / 170 个 Skill | **中文教育 Skill 大礼包**：教材同步、错题复盘、每日练、备考 |

另外三个看一眼就够，没深挖：

- [jinzoutu/kids-learning-dsh](https://github.com/jinzoutu/kids-learning-dsh)：3-6 岁 DSH 插件，但**使用者是大人**（家长/幼师），不是孩子直接聊
- [Lucius1105/daihaowa-ai-parenting-expert](https://github.com/Lucius1105/daihaowa-ai-parenting-expert)：AI 育儿专家，家长侧话术
- [ChatGPT3a01/claude-educational-ai-skills](https://github.com/ChatGPT3a01/claude-educational-ai-skills)：教育科技技能集（繁体）

---

## 二、最值得抄的三样

### 1. `learner-diagnosis.md` —— 学情诊断（**最有价值**）

`teacher-skill/ref/learner-diagnosis.md` 有 178 行，写得很扎实。它解决的是我们缺的那块：**怎么判断孩子掌握到哪**。

**三个维度**：知识储备 / 理解能力 / 学习习惯。

**三级判定**（满足 2 条以上才判）：

| 级别 | 判定特征 | 教学策略 |
|---|---|---|
| 🟢 强 | 能准确描述核心概念、有实际使用经验、提问有深度 | 跳过基础、聚焦原理、探究式提问 |
| 🟡 中 | 有模糊印象但概念不清、能答基础题但中高难度困难 | 系统梳理、脚手架（示范→共做→独立） |
| 🔴 弱 | 完全没背景、术语陌生、基础题也答不上 | 从零讲、生活化类比、小步快跑、**多用选择题降低回答压力** |

**持续诊断信号表**（这条最实用）：

| 信号 | 含义 | 调整 |
|---|---|---|
| 连续答对理解检查题 | 可能低估了 | 提难度、加快 |
| 连续答错 / 说「不懂」 | 可能高估了 | 降难度、多讲 |
| 主动提深入问题 | 有潜力 | 给更深内容 |
| 长时间沉默 / 极简回答 | 跟不上或失去兴趣 | 停下来检查理解 |
| 主动要求「跳过」 | 太简单了 | 跳过基础 |

**四条诚实边界**（原文就叫这个）：

1. **诊断是初始假设，不是结论**——用「我初步判断」而不是「你确实是」
2. **用户自我评估会偏**——达克效应：弱的人高估，强的人低估；**以实际表现为准，不当面指出差距**
3. **能力等级是动态的**——「强/中/弱」是对**特定主题、特定时间**的判断；永远说「你在这个主题上目前是入门」，不说「你是弱基础学生」
4. **文化差异**——有些孩子习惯谦虚（低估）、有些习惯顺从（不问）

> 第 3 条几乎就是「不许把孩子定型」的具体话术版本，可以直接搬。

### 2. hermes 的 frontmatter 元数据（**结构值得抄**）

每个 SKILL.md 的头部长这样：

```yaml
name: "junior-english-vocabulary-daily"
description: "..."
metadata:
  hermes:
    tags: ["education", "junior", "英语", "词汇", "每日打卡"]
    category: "daily-practice"
    stages: ["junior"]           # 学段
    subjects: ["英语"]            # 科目
    abilities: ["词汇"]           # 能力维度
    scenarios: ["每日打卡", "中考复习"]
    quality_tier: "curated"
    requires_tools: ["context.load", "workflow.create", "memory.write"]
    requires_data: ["年级/水平", "今日知识点或单元", "可用时间", "最近错题或薄弱点"]
```

正文还有固定小标题：**Problem / Best For / Not For / Inputs / Workflow**。

**这套「学段 × 科目 × 能力 × 场景」四维索引**，正好适合我们以后按需加载——
比如孩子问数学题，就按 `stages + subjects=数学 + abilities` 检索对应 Skill，而不是全塞进提示词。

### 3. 「宁可低估」这一条

> 如果不确定，宁可按低一档教学，用户会觉得轻松而非吃力。

跟我们「过程优先」是互补的：**宁可教得慢一点、低一点，也不要让孩子觉得被为难。**

---

## 三、不能照抄的地方

| 它们的设计 | 我们的情况 |
|---|---|
| 面向**成年人/自主学习者**（「你学这个是为了什么工作」） | 我们是**孩子**，问「为什么学」会让他茫然 |
| 教师视角（诊断学生、备课、出题） | 我们是**陪孩子的人**，语气不能是「老师对学生」 |
| 「强/中/弱」三段分级 | 孩子更容易被标签伤到，要用「这个知识点你现在到哪一步」 |
| 大量教材版本适配（人教/北师大/苏教） | 现在没这个需求，等有真实用户再说 |

---

## 四、建议怎么用（三条）

1. **把 `learner-diagnosis` 的信号表 + 诚实边界融进我们已有的 `child-learning-science`**——
   不新建 Skill，只补「怎么判断掌握程度」这一节。成本最低，收益最大。
2. **给 `skills.py` 加四维元数据**（stages / subjects / abilities / scenarios）——
   以后挂学科 Skill 时能精准加载，不会互相冲突。
3. **教材同步类暂时不接**——170 个 Skill 是给「有教材、有考试」的场景用的，
   我们连真实用户都没有，接了也是摆设。

---

## 五、下一步（等你定）

- [ ] 把诊断信号表写进 `child-learning-science`（半小时）
- [ ] `skills.py` 加元数据字段（一小时）
- [ ] 动态学习状态表（大工程，要动数据库）
