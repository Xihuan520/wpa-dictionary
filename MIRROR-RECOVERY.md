# wpa-dictionary 第二轮恢复与核验

- 生成时间：2027-01-01T14:57:47.474866+00:00
- 上游：https://github.com/conwnet/wpa-dictionary
- 镜像：https://github.com/Xihuan520/wpa-dictionary
- 恢复前目标提交：`80ef5feec0785f65cbe236330094199f83022338`
- 恢复后目标提交：`4f3c59d3d71177bc3f5638b8d98fbfcad5370f54`
- 归档 Release：https://github.com/Xihuan520/wpa-dictionary/releases/tag/mirror-recovery-r2-20270101-225747
- 已删除 PR 补丁的最终归档 Release：https://github.com/Xihuan520/wpa-dictionary/releases/tag/mirror-reconstruction-final-r5-20270101-231416

## 本轮处理

1. 重新下载 2 个 PR 的 `.patch` 与 `.diff`，成功 4/4。
2. 对已删除或当前 API 不可见的 PR #17、#18 保存 API 错误、HTTP 状态和 Git 引用证据；其提交对象仍在 bundle 中。第四轮进一步从 `merge-base`、提交链和树对象重建累积二进制 diff 与逐提交 `format-patch`。
3. 扫描 Issue/PR 正文、评论、Review、时间线及 GitHub 元数据：识别源码文件链接 16 个，具体文件 具体文件 Git 对象校验成功 15 个，API 模板跳过 1 个。
4. 识别并下载真正的 Issue/PR 附件：0 个，成功 0 个。
5. 归档 Issue/PR 参与者头像：29 个，成功 29 个。
6. 上游 Release 附件数量为 0；Wiki 仓库不存在；Actions 运行数量为 0。

## PR 补丁

| PR | 类型 | 状态 | 大小 | SHA256 |
|---:|---|---|---:|---|
| #4 | patch | 成功 | 15554551 | `747355884a0e7ed98d6635f9aeba5b1b7e9fa6485a86b06866fe8b40e0c96fa4` |
| #4 | diff | 成功 | 15552992 | `351f0511d345b52f40d5eea90bab47102a3ce8cfc5f6e184f3dc867cb6235eb5` |
| #6 | patch | 成功 | 373 | `57ecf6df6976ed1ad89719c0731b388cd98b088b0d1cf68b52aa05f08f321f5e` |
| #6 | diff | 成功 | 107 | `417d74227254192957d6fcdd2427feddf93431b4cd1015a315a06acd13f8e45e` |

## 已删除/不可见 PR 的 Git 引用

| PR | Git ref | SHA | API | 补丁 |
|---:|---|---|---|---|
| #17 | `refs/pull/17/head` | `c8495c6ae1f379007ae1e32ed440b067e747d434` | 404 | 原始端点 404；R4 已重建 2 个提交的累积 diff 与 format-patch |
| #18 | `refs/pull/18/head` | `bcc30ef333108fe31d8fb87c5c5710eb5eb488db` | 404 | 原始端点 404；R4 已重建 12 个提交的累积 diff 与 format-patch |

## 附件结论

首轮把 PR 正文中的 GitHub `contents/blob/raw` 源码链接识别成了二进制附件。这些 URL 指向的是密码字典源文件，已由完整 Git 历史、源码包和 bundle 保留；第二轮逐个用对应提交的 Git 对象校验，结果见 `mirror/attachments/github-source-links/source-link-verification.json`。

本轮没有发现 `user-attachments`、`user-images`、Release 资产或其他真实 Issue 附件。头像属于参与者身份元数据，已额外归档到 `mirror/attachments/avatars/`。

## 保留的限制

- PR #17、#18 的 GitHub API 与网页补丁返回 404，通常表示 PR 或其源仓库已删除；其 `refs/pull/*/head` 引用、提交对象和 API 错误均已保留。第四轮生成的补丁是从本地 Git 对象重建，不是删除前的 GitHub 原始下载文件；若曾发生强制推送、压缩提交或基准分支变更，可能与原始 PR 补丁存在差异。详见 `mirror/recovery/deleted-pr-reconstruction-r4.md`。
- 上游没有 License 文件，镜像未自行添加许可证；版权仍归原作者。
- 首轮的失败 JSONL、原始 Issue/PR JSON、失败下载响应和校验文件均未删除。
