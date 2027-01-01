# 已删除 PR 补丁的 Git 对象重建（第四轮）

- 生成时间：2027-01-01T15:11:00.871708+00:00
- 重建前镜像提交：`021bfcdc3a78dc43238c56fbe7c6c3c047bb46cf`
- 上游默认分支：`master`
- 上游最终提交：`a7c1344b6726b484fc5f851d9847f3395f4ad075`

## 重建结果

| PR | 合并基准 | PR head | 提交数 | 累积二进制 diff | 逐提交 format-patch |
|---:|---|---|---:|---|---|
| #17 | `a7c1344b6726` | `c8495c6ae1f3` | 2 | `mirror/pulls/reconstructed/0017-reconstructed-cumulative.diff` (8998 B) | `mirror/pulls/reconstructed/0017-reconstructed-commits.patch` (9702 B) |
| #18 | `a7c1344b6726` | `bcc30ef33310` | 12 | `mirror/pulls/reconstructed/0018-reconstructed-cumulative.diff` (31584720 B) | `mirror/pulls/reconstructed/0018-reconstructed-commits.patch` (31588943 B) |

## 提交清单

### PR #17

- `c8495c6ae1f379007ae1e32ed440b067e747d434` 2025-08-08T06:47:09+08:00 12private12 <120792mon@gmail.com> — Delete README.md
- `c9d0dc6258cd9903c4b3d21bb06b0d634ed3359b` 2025-08-08T06:46:40+08:00 12private12 <120792mon@gmail.com> — Update README.md

### PR #18

- `bcc30ef333108fe31d8fb87c5c5710eb5eb488db` 2025-08-08T06:50:44+08:00 12private12 <120792mon@gmail.com> — Delete other-0.txt
- `1576b56806afbaccb31a221d09ba1cb5632c80ff` 2025-08-08T06:50:29+08:00 12private12 <120792mon@gmail.com> — Delete other-1.txt
- `e4092f1da8bf1405de34f62d8e0ae26e29b66a73` 2025-08-08T06:50:16+08:00 12private12 <120792mon@gmail.com> — Delete common.txt
- `fc2cdca80ead765cc62d1aee212047b63549235e` 2025-08-08T06:49:55+08:00 12private12 <120792mon@gmail.com> — Delete birthday_lddmmyyyy.txt
- `064f7092d695f73a017bd638d49d3f7337af7c4e` 2025-08-08T06:49:45+08:00 12private12 <120792mon@gmail.com> — Delete birthday_ddmmyyyy.txt
- `0c3eb0bfc58d42b236cbbdd61aac137847ac41a4` 2025-08-08T06:49:16+08:00 12private12 <120792mon@gmail.com> — Delete birthday_Uddmmyyyy.txt
- `320d2ecf9b511632c50c193a7dadf08b5ed53590` 2025-08-08T06:49:07+08:00 12private12 <120792mon@gmail.com> — Delete birthday.txt
- `0e8af46f51397c841a3f8007513d4217ccd2d554` 2025-08-08T06:48:55+08:00 12private12 <120792mon@gmail.com> — Delete other-2.txt
- `c47bb040b074f3aa18b1584c6cd88cebe0ebfd37` 2025-08-08T06:48:01+08:00 12private12 <120792mon@gmail.com> — Delete english.txt
- `7e1b494018e8664b4e5b3419aeb212eef2dc5c3b` 2025-08-08T06:47:48+08:00 12private12 <120792mon@gmail.com> — Delete normalize.py
- `c8495c6ae1f379007ae1e32ed440b067e747d434` 2025-08-08T06:47:09+08:00 12private12 <120792mon@gmail.com> — Delete README.md
- `c9d0dc6258cd9903c4b3d21bb06b0d634ed3359b` 2025-08-08T06:46:40+08:00 12private12 <120792mon@gmail.com> — Update README.md

## 方法与边界

对每个保留的 `refs/archive/pr/N/head`：

1. 用 `git merge-base master <pr-head>` 找到与上游默认分支的共同祖先；
2. 用 `git diff --binary <base> <head>` 生成累积代码差异；
3. 用 `git format-patch --binary --stdout <base>..<head>` 生成逐提交补丁；
4. 同时保存 `git diff --stat`、提交清单、原始 404 证据和 SHA256。

PR #18 的提交链包含 PR #17 的两个提交，因此其累积 diff 覆盖 PR #17 的改动并继续删除后续字典文件。

这些文件是根据本地完整 Git 对象重建的补丁，不是 GitHub 页面在删除前返回的原始 PR 附件。若上游曾在删除前强制推送、压缩提交或改变目标分支基准，GitHub 原始补丁可能与这里的结果不同；但当前保留的 head、base、提交元数据、树对象和二进制差异均已可核验。

机器可读清单：`mirror/pulls/reconstructed/reconstruction-manifest.json`。
