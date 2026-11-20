<!-- ppt-master-schema: spec-lock/v1 -->
# Execution Lock

## canvas
- viewBox: 0 0 1280 720
- format: PPT 16:9

## communication
- primary_language: zh-CN
- audience: 有 A 股实战炒股经验但无编程开发背景的个人投资者、策略跟单订阅者与投资合伙人
- objective: 剖析量化主导市场下散户痛点并系统展示 Q-Hunter 攻防策略、三档组合、纪律执行与浮盈落袋能力，使受众理解并认可其体系化交易价值
- core_message: 在量化机器主导边际定价的 A 股市场，Q-Hunter 以“先风控排雷、再共振猎机、严控仓位执行、高水位浮盈落袋”的四步闭环，帮实战股民把交易经验升级为全天候、零情绪的体系化战力
- consumption_mode: balanced

## mode
- mode: custom
- mode_references: pyramid, narrative
- mode_behavior: 开篇（P01-P03）以 narrative 叙事弧线切入 A 股量化主导格局与散户三大痛点，制造认知转折并引出四步破局闭环；主体章节（P04-P12）采用 pyramid 结论先行结构，每页标题均为明确判断句，下设结构化证据矩阵、对比维度或执行机制，并在页底收束为一条可落地的实战操盘结论。

## visual_style
- visual_style: custom
- visual_style_references: swiss-minimal, editorial, data-journalism
- visual_style_behavior: 以 swiss-minimal 的严谨多列栅格与清晰留白为骨架，融合 editorial 的眉题（Kicker）、细分割线与重点引述框，以及 data-journalism 的高信息密度策略矩阵、对比面板与多空语义着色（猎机进攻用赤红、风控排雷用深绿、浮盈锁利用琥珀金、投研底色用深藏青），不使用杂乱装饰，靠结构对比与数据层级承载专业感。

## colors
- background: #F8FAFC
- secondary_bg: #EEF2F6
- surface: #FFFFFF
- primary: #0F2942
- accent: #D92D20
- secondary_accent: #D97706
- positive: #15803D
- warning: #B45309
- negative: #B91C1C
- body_text: #1E293B
- secondary_text: #475569
- divider: #CBD5E1
- grid: #E2E8F0

## typography
- font_family: Microsoft YaHei, Arial
- title_family: SimHei, Trebuchet MS
- body_family: Microsoft YaHei, Arial
- display_family: SimHei, Trebuchet MS
- cover_title_family: SimHei, Trebuchet MS
- hero_number_family: SimHei, Trebuchet MS
- cover_title: 52
- hero_number: 44
- title: 36
- subtitle: 28
- lead: 24
- body: 22
- annotation: 18
- footnote: 14

## icons
- library: tabler-outline
- stroke_width: 2
- inventory: tabler-outline/shield-check, tabler-outline/shield-lock, tabler-outline/alert-triangle, tabler-outline/ban, tabler-outline/radar, tabler-outline/target-arrow, tabler-outline/bolt, tabler-outline/flame, tabler-outline/trending-up, tabler-outline/chart-bar, tabler-outline/chart-pie, tabler-outline/activity, tabler-outline/clock, tabler-outline/coin, tabler-outline/lock, tabler-outline/bell-ringing, tabler-outline/device-mobile, tabler-outline/filter, tabler-outline/adjustments-horizontal, tabler-outline/layers-intersect, tabler-outline/circle-check, tabler-outline/award, tabler-outline/compass

## page_rhythm
- P01: anchor
- P02: dense
- P03: breathing
- P04: dense
- P05: dense
- P06: dense
- P07: breathing
- P08: dense
- P09: dense
- P10: breathing
- P11: dense
- P12: anchor

## pptx_structure
- mode: flat

## forbidden
- `mask`, `<style>`, `class`, external CSS, `<foreignObject>`, `textPath`, `@font-face`, `<animate*>`, `<set>`, `<script>` / event attributes, `<iframe>`
- HTML named entities in text; write typography as raw Unicode and escape XML reserved characters
- 不要关注技术细节、数据源质量等 (user)
