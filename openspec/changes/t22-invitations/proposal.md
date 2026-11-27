# T22 资格与唯一考次

## Why

岗位匹配完成后需要安全转换为唯一考次，供 T23 发送。

## What Changes

- 增量实现 API-059、API-062、API-063。
- 消费匹配完成和岗位启用事件；在同一事务记录考次、通知及短期密文。
- 岗位开启自动邀考不依赖向量检索。

## Impact

- Affected specs: exam-invitations
- Affected code: assessment, evaluation, scheduler, jobs
