"""分批申赎 · 高水位业绩费回测台账。

包结构：
- config：运行环境与 SQLite 路径；
- units：净值/费额单位约定与精确分数序列化；
- errors：业务退回异常；
- db：SQLite schema、连接与写事务；
- schemas：FastAPI 请求/回执模型（含转让）；
- ledger：申购、结费、赎回、转让与三桶汇总核心记账；
- main：FastAPI 路由与 /docs。
"""

__version__ = "1.1.0"
