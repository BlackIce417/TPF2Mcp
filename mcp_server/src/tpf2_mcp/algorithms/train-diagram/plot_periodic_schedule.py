"""Render an offline periodic timetable and its full-route circulation proof."""
from __future__ import annotations
import os
from collections import defaultdict
COLORS = ['#187a99', '#d17b25', '#7d51aa']
CODES = ['A','B','C']


def clock(t):
    t=round(t)
    return f'{t//60:02}:{t%60:02}'


def corridor_calls(plan, rotation):
    p=plan['profiles'][rotation['service']]
    calls=[]
    for direction,start in enumerate((rotation['departure_s'],rotation['return_departure_s'])):
        for i,c in enumerate(p['templates'][direction]):
            if direction==1 and i==0:
                calls[-1]['departure_s']=start
            else:
                calls.append(dict(station_name=c['station_name'],km=c['km'],arrival_s=c['arrival_s']+start,departure_s=c['departure_s']+start))
    return calls


def render(plan,output):
    os.environ['MPLCONFIGDIR']=str(output/'.mplconfig')
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.ticker import MultipleLocator
    plt.rcParams.update({'font.family':'Microsoft YaHei','axes.unicode_minus':False,'font.size':11})
    period=plan['period_s']; profiles=plan['profiles']; stations=plan['stations']
    legend=[Line2D([0],[0],color=COLORS[i],lw=2.5,label=f"{CODES[i]}  {p['name']} · {p['fleet_size']}列 / {plan['search']['service_counts'][i]}对") for i,p in enumerate(profiles)]
    for begin,end,filename,title in [(0,7200,'timetable-0-120min.png','120分钟周期运行图'),(0,2400,'timetable-first-40min.png','前40分钟放大'),(6000,8400,'timetable-cycle-seam.png','100—140分钟：跨周期接续')]:
        fig,ax=plt.subplots(figsize=(22 if end-begin>3600 else 17,10),facecolor='#faf9f5')
        fig.subplots_adjust(left=.095,right=.975,top=.79,bottom=.21)
        fig.text(.095,.95,f'汉口—孝感东 | {title}',fontsize=23,weight='bold',color='#172d3d')
        fig.text(.095,.907,'班次按线路编排，不绑定具体车号；长途区间外运行、停站及折返均计入车辆周转。',fontsize=12)
        fig.legend(handles=legend,loc='upper left',bbox_to_anchor=(.09,.875),ncol=3,frameon=False,fontsize=11)
        for station in stations:
            ax.axhline(station['km'],color='#bfc8cb',lw=.8,zorder=0)
        for r in plan['rotations']:
            si=r['service']; calls=corridor_calls(plan,r)
            for q in range(-2,3):
                shift=q*period
                first,last=calls[0]['departure_s']+shift,calls[-1]['arrival_s']+shift
                if first>end or last<begin:continue
                color=COLORS[si]
                for a,b in zip(calls,calls[1:]):
                    ax.plot([(a['departure_s']+shift)/60,(b['arrival_s']+shift)/60],[a['km'],b['km']],color=color,lw=1.4,clip_on=True)
                for call in calls[1:-1]:
                    if call['departure_s']>call['arrival_s']:
                        ax.plot([(call['arrival_s']+shift)/60,(call['departure_s']+shift)/60],[call['km']]*2,color=color,lw=2.3)
                # The local service remains at Hankou. Long-distance services leave this chart.
                end_wait=(r['next_departure_s'] if si==0 else r['hankou_return_s']+profiles[si]['stops'][profiles[si]['home_index']]['dwell_s'])+shift
                ax.plot([last/60,end_wait/60],[0,0],color=color,lw=2.3)
                if begin<=first<end and end-begin<=3600:
                    ax.annotate(f'{CODES[si]}{r["index"]+1:02}',(first/60,0),xytext=(0,9),textcoords='offset points',ha='center',fontsize=8,color=color)
        if begin<=period<=end:
            ax.axvline(period/60,color='#a53637',ls='--',lw=1.6)
            ax.annotate('120:00 = 下周期 00:00\n汉口接续发车 A01',xy=(120,0),xytext=(-112,38),textcoords='offset points',fontsize=10,color='#a53637',arrowprops=dict(arrowstyle='->',color='#a53637'))
        ax.set_xlim(begin/60,end/60);ax.set_ylim(stations[-1]['km']+.55,-.55)
        ax.set_yticks([s['km'] for s in stations],[s['name'] for s in stations])
        ax.xaxis.set_major_locator(MultipleLocator(10 if end-begin>3600 else 5))
        ax.xaxis.set_minor_locator(MultipleLocator(1))
        ax.grid(axis='x',which='major',color='#bfc8cb',lw=.7)
        ax.grid(axis='x',which='minor',color='#dce1e3',lw=.4)
        ax.set_facecolor('#faf9f5');ax.spines[['top','right']].set_visible(False)
        ax.set_xlabel('从首班汉口发车起累计的游戏仿真分钟（暂停停止、倍速加快）',labelpad=13)
        ax.set_ylabel('车站；纵向按站界之间累计距离排列',labelpad=15)
        fig.text(.095,.105,'斜线为运行，横线为停站/折返；V形两臂对应去程与回程。班次编号不代表游戏车号。',fontsize=11)
        fig.text(.095,.071,'运行取有效 sectionTimes 中位数（已含咽喉），普通停站20秒、折返至少60秒；未停站处通过时刻按距离插值。',fontsize=10,color='#566774')
        fig.text(.095,.04,'离线试排，未下发游戏。同向轨迹最小计划间隔45秒；尚未校验实际闭塞、站台占用及对向咽喉冲突。',fontsize=10,color='#566774')
        fig.savefig(output/filename,dpi=150);plt.close(fig)
    render_circulation(plan,output,plt)


def render_circulation(plan,output,plt):
    """Show anonymous slot paths, including trips originating in earlier periods."""
    from matplotlib.patches import Patch
    from matplotlib.ticker import MultipleLocator
    period=plan['period_s']; nodes=plan['event_graph']['nodes']
    per_rotation=defaultdict(list)
    for edge in plan['event_graph']['edges']:
        per_rotation[edge['source'].split(':')[0]].append(edge)
    row=0;labels=[]
    fig,ax=plt.subplots(figsize=(22,7),facecolor='#faf9f5')
    fig.subplots_adjust(left=.15,right=.975,top=.77,bottom=.20)
    for si,p in enumerate(plan['profiles']):
        rotations=sorted([r for r in plan['rotations'] if r['service']==si],key=lambda r:r['index'])
        count=len(rotations)
        for slot in range(p['fleet_size']):
            labels.append(f'{CODES[si]} 匿名周转 {slot+1}')
            for n in range(-3*count,4*count):
                if n%p['fleet_size']!=slot:continue
                q,j=divmod(n,count);r=rotations[j]
                for edge in per_rotation[r['id']]:
                    a=nodes[edge['source']];b=nodes[edge['target']]
                    start=a['time_s']+q*period;end=start+edge['duration_s']
                    if end<=0 or start>=2*period:continue
                    # Off-corridor part starts at the home_index arrival; its travel is gray.
                    home_time=r['hankou_return_s']
                    outside=si>0 and a['time_s']>=home_time and edge['kind']=='RUN'
                    face='#b7c0c5' if outside else (COLORS[si] if edge['kind']=='RUN' else '#faf9f5')
                    ax.broken_barh([(start/60,(end-start)/60)],(row-.29,.58),facecolors=face,edgecolors=COLORS[si],linewidth=.6)
            row+=1
    ax.set_xlim(0,240);ax.set_ylim(row-.5,-.7);ax.set_yticks(range(row),labels)
    ax.axvline(120,color='#a53637',ls='--',lw=1.5)
    ax.xaxis.set_major_locator(MultipleLocator(10));ax.grid(axis='x',alpha=.25)
    ax.set_facecolor('#faf9f5');ax.spines[['top','right']].set_visible(False)
    ax.set_xlabel('累计游戏仿真分钟')
    fig.text(.15,.93,'全交路周转核对 | 现有7列车，无跨周期重置',fontsize=21,weight='bold')
    fig.text(.15,.872,'A、B各3条匿名周转链，C为1条。这里只证明车辆数足够，不指定由哪辆游戏列车执行。',fontsize=11)
    fig.legend(handles=[Patch(facecolor=COLORS[0],label='彩色：汉口—孝感东区间运行'),Patch(facecolor='#b7c0c5',label='灰色：长途区间外运行'),Patch(facecolor='#faf9f5',edgecolor='#566774',label='空心：停站、折返与衔接等待')],loc='upper left',bbox_to_anchor=(.145,.845),ncol=3,frameon=False)
    fig.text(.15,.115,'120分钟重复的是班次。匿名车辆可以交换执行同相位班次；A、B的完整同车周转排列在360分钟复原。',fontsize=11)
    fig.text(.15,.075,'机场命名线路当前实际远端站为鄂州东；按快照真实停站序列计入全部外线时间。',fontsize=10,color='#566774')
    fig.savefig(output/'full-route-circulation.png',dpi=150);plt.close(fig)


def write_report(plan,output):
    lines=['# 汉口—孝感东周期试排','',
           '120分钟重复；未下发游戏。配属数量从本轮共享内存快照读取，不绑定具体列车。',
           f"快照时间戳：{plan['snapshot_timestamp']}；session：`{plan['source_session']}`。",
           '', '| 线路 | 配属 | 基础完整周转 | 每周期区间班次（每方向） | 平均同线发车间隔 | 平均完整周转 |',
           '|---|---:|---:|---:|---:|---:|']
    period=plan['period_s']
    for si,p in enumerate(plan['profiles']):
        count=plan['search']['service_counts'][si]
        lines.append(f"| {p['name']} | {p['fleet_size']} | {clock(p['base_rotation_s'])} | {count} | {clock(period/count)} | {clock(p['fleet_size']*period/count)} |")
    lines+=['','普通停站20秒，折返至少60秒，并尊重原线路最小等待时间。额外等待放在汉口或孝感东。',
            '运行时间取同线车辆有效sectionTimes中位数，四舍浮点误差后向上取整到秒；0值不参与。咽喉已在记录中，不另加一次。',
            '班次数=floor(0.9×配属数×周期/基础完整周转)，这是留10%车辆时间余量的演示策略，不是最优运能。',
            '先生成大致均匀的候选发车顺序，再解差分约束。汉口发车允许相对候选时刻前后移动150秒；同向不安排越行。',
            '同向45秒是示例轨迹间隔，没有验证为游戏实际信号安全间隔。快车不停站的通过时刻按距离线性插值。',
            '', '## 两端计划停留（分钟:秒）','', '| 线路 | 孝感东最短—最长 | 汉口再次北上前最短—最长 |','|---|---:|---:|']
    for si,p in enumerate(plan['profiles']):
        rows=[r for r in plan['rotations'] if r['service']==si]
        x=[r['xiaogan_dwell_s'] for r in rows];h=[r['hankou_dwell_s'] for r in rows]
        lines.append(f"| {p['name']} | {clock(min(x))}—{clock(max(x))} | {clock(min(h))}—{clock(max(h))} |")
    lines+=['','长途汉口等待发生在完成外线返回之后；不把整个外线过程画成汉口停站。',
            '', '## 闭合检查','',
            f"{plan['validation']['graph_edges_checked']}条事件边核验通过；最小同向计划间隔{plan['validation']['minimum_same_direction_gap_s']:.2f}秒。",
            '每条线的完整周转时间总和=配属数×120分钟；每个班次都有且仅有一个前序和后续班次。',
            '各站在0与120分钟的存车数量相同；全部位置上的资源数保持3、3、1。120分钟汉口继续发A01。',
            'A/B班次数20/7不能被配属数3整除，因此120分钟后同相位班次可以由另一辆车接替；匿名同车排列需360分钟复原。这不妨碍120分钟班次图重复。',
            '', '## 尚未解决的执行条件','',
            '列车104没有有效运行记录，当前按同线统计为其安排运能；没有确认其当前是否可立即出车。',
            '尚未校验站台占用、对向咽喉和信号闭塞；长途区间外与其他线路的冲突未排。',
            '当前拓扑汉口/后湖站界存在争议，纵轴是站界距离示意；sectionTimes只是最近记录，不保证未来每次达到计划。',
            '不按当前车辆位置接入本图，尚无自动调度或当前状态到周期稳态的过渡计划。',
            '', '## 班次与跨周期接续','',
            '| 班次 | 线路 | 汉口出发 | 孝感东到达 | 孝感东出发 | 返回汉口 | 完整线路接下班 | 下班所在周期 |',
            '|---|---|---:|---:|---:|---:|---|---:|']
    for r in sorted(plan['rotations'],key=lambda r:r['departure_s']):
        p=plan['profiles'][r['service']]
        lines.append(f"| {r['id']} | {p['name']} | {clock(r['departure_s'])} | {clock(r['departure_s']+p['outbound_s'])} | {clock(r['return_departure_s'])} | {clock(r['hankou_return_s'])} | {r['next_rotation_id']} @ {clock(r['next_departure_s'])} | +{r['next_period_offset']} |")
    lines+=['','## 文件结构','','timetable.json包含profiles、rotations和event_graph；event_graph由nodes、edges、adjacency构成有向邻接表。',
            '边类型RUN/DWELL/TURNAROUND/CIRCULATION，跨周期边显式保存target_period_offset。原始车辆ID仅保存在fleet_source作为输入依据，不作为班次绑定。']
    (output/'schedule.md').write_text('\n'.join(lines),encoding='utf-8')
