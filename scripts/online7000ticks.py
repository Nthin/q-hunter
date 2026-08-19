from stock_sdk import *

rd_online=init("8.138.149.215",7899)
from datetime import datetime
import time


#一次性拉取7000+ticks(最后三秒) 开盘期间最新tick

for i in range(2):
    t=time.time()
    start=datetime.fromtimestamp(time.time()-3).strftime("%Y%m%d%H%M%S")

    last7000ticks = rd_online.vals("realticks","*",f"{start}<N").do()
    #[时间，code,价格，涨幅，涨跌额，成交量(手)，成交额(元)，换手率，振幅]
    ['20260814145503', '688825', '52.88', '-0.0120', '-0.64', '4653776', '25386081354', '0.1033', '0.0596']
    print(time.time()-t,last7000ticks[:1])

#一次性拉取某只688825历史ticks(含最新)

t=time.time()
start=datetime.fromtimestamp(time.time()-8*3600).strftime("%Y%m%d%H%M%S")

lastticks = rd_online.vals("realticks","688825",f"{start}<N").do()
#[时间，code,价格，涨幅，涨跌额，成交量(手)，成交额(元)，换手率，振幅]
['20260814145503', '688825', '52.88', '-0.0120', '-0.64', '4653776', '25386081354', '0.1033', '0.0596']
print(time.time()-t,lastticks)


#一次性拉取多只159003，688825历史ticks(含最新)
codes=["159003","688825"]
t=time.time()
start=datetime.fromtimestamp(time.time()-8*3600).strftime("%Y%m%d%H%M%S")
pipeline=rd_online.pipe()
for code in codes:
    pipeline.mvals("realticks",code,f"{start}<N").do()
lastticks = pipeline.do()
#[时间，code,价格，涨幅，涨跌额，成交量(手)，成交额(元)，换手率，振幅]
['20260814145503', '688825', '52.88', '-0.0120', '-0.64', '4653776', '25386081354', '0.1033', '0.0596']
print(time.time()-t,lastticks)

#注意：如果请求数据过大
#下载时间将超过3秒（超过了最新tick时间）
#你就无法拉取到最新实时行情。
#建议单次一次性拉取7000+ticks(最后三秒)约0.05~0.5秒，再rd.set本地缓存/内存缓存读取。