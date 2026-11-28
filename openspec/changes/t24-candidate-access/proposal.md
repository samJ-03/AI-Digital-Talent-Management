# T24 候选人入口与邮箱核验

## Why

考生需要通过邀请链接与邮件验证码进入本次考试，后台账号与考生身份保持隔离。

## What Changes

- 接入 API-064/065/066：交换邀请、申请验证码、核验并下发本考次会话。
- 复用邮件队列和考次邮箱快照，Redis 管理短期上下文、限频和验证码的原子消费。
- 每次使用都复核当前邀请及考次关系，撤销或轮换后旧凭据失效。

## Impact

- Affected specs: candidate-access；FR-10，T24。
- Affected code: assessment、notifications、FastAPI 应用组装。
- 无数据库迁移；开考、作答、交卷与候选人页面分别由 T25、T29 交付。
