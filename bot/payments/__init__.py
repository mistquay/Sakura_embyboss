"""
付费商品（购买注册 / 购买续期）。

- base / epay_gateway / qr：易支付 V1 网关（签名、验签、下单、查单）与二维码渲染，借用自 Laiqingde/embyboss
- epay_v2_gateway / gateways：易支付 V2 网关（RSA 签名），按 pay.version 选网关
- service：按商品下单、限流、到账处理（锁订单行、核对金额、幂等）、查单确认、用户取消、管理员关单/补单
- fulfill：开通（续期复用续期码同一段规则；注册走现有「创建账户」对话和注册队列）
- qr_messages：二维码消息的删除 / 置为已失效（尽力而为）
- reconcile：定时对账、超时关单、已付未开通的补偿重试
"""
