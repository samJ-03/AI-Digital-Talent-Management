# T23 邀考投递与显式重发

## Why

T22 已生成唯一考次和待发通知。T23 将通知可靠交给邮件服务，并把结果未知的发送交给 HR 核对。

## What Changes

- 注册现有后台框架的邀考通知任务，队列只传任务 ID。
- 在 SMTP 之前保存发送标记，区分已接受、失败、未知和取消。
- 实现 API-061，授权 HR 同考次轮换令牌并冻结当前可用邮件修订。

## Impact

- Affected specs: exam-invitations；基线 09/T23、API-061、AT-09。
- Affected code: assessment、notifications、runtime。
- 候选人核验继续归 T24；没有新增表、生产部署或外部发信测试。
