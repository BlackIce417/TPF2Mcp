"""Offline plots sourced exclusively from expanded timetable instances."""
from pathlib import Path

from .generate_timetable import expand_window


def format_time(seconds):
    sign = '-' if seconds < 0 else ''
    seconds = round(abs(seconds))
    return f'{sign}{seconds//60:02d}:{seconds%60:02d}'


def render_timetable(plan, output, start_s=0, end_s=None):
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from matplotlib.lines import Line2D
    from matplotlib.ticker import MultipleLocator, FuncFormatter
    end_s = plan['period_seconds'] if end_s is None else end_s
    window = expand_window(plan, start_s, end_s)
    plt.rcParams.update({'font.family':'sans-serif',
                         'font.sans-serif':['Microsoft YaHei','SimHei','Noto Sans CJK SC','DejaVu Sans'],
                         'axes.unicode_minus':False, 'font.size':10})
    fig, (ax, fleet_ax) = plt.subplots(2,1,figsize=(23,12),facecolor='#faf9f5',
                                      gridspec_kw={'height_ratios':[3,1.3]})
    fig.subplots_adjust(left=.10,right=.98,top=.85,bottom=.08,hspace=.32)
    fig.text(.10,.957,'汉口—孝感东 | 班次运行图与车辆周转',fontsize=23,weight='bold')
    fig.text(.10,.919,'上图：每条线是一趟班次；下图：实体列车的完整交路。时间持续增长，跨周期任务连续。',fontsize=12)
    rotations = plan['rotations']
    fig.legend(handles=[Line2D([0],[0],color=r['color'],lw=3,label=r['line_name']) for r in rotations],
               loc='upper left',bbox_to_anchor=(.10,.90),ncol=3,frameon=False)
    stations = sorted(plan['stations'].values(),key=lambda r:r['km'])
    for station in stations:
        ax.axhline(station['km'],color='#c4c6c5',lw=.7,zorder=0)
    for region in plan['station_regions']:
        if region['projected_span_km']:
            ax.axhspan(*region['projected_span_km'],color='#dfc675',alpha=.16,zorder=0)
    short_window = end_s-start_s <= 2400
    line_numbers = {r['line_id']:i+1 for i,r in enumerate(rotations)}
    for trip in window['trips']:
        calls = trip['calls']
        for i,(a,b) in enumerate(zip(calls,calls[1:])):
            ax.plot([a['departure_s']/60,b['arrival_s']/60], [a['distance_km'],b['distance_km']],
                    color=trip['color'],lw=1.3)
            if i+1 < len(calls)-1:
                ax.plot([b['arrival_s']/60,b['departure_s']/60],[b['distance_km']]*2,
                        color=trip['color'],lw=2.2)
        if short_window and trip['direction']=='OUTBOUND' and start_s <= trip['departure_s'] < end_s:
            label=f"{line_numbers[trip['line_id']]}线 {trip['trip_id'].split('-')[-1]}"
            ax.text(trip['departure_s']/60+.14,.12,label,color=trip['color'],fontsize=8,rotation=60,clip_on=True)
    # Terminal dwell joins consecutive directional trips; it is defined once in each duty.
    names = {}
    for binding in plan['assignments']:
        names.setdefault(binding['vehicle_id'],binding['display_name'])
    rows = {vehicle:i for i,vehicle in enumerate(names)}
    for duty in window['duties']:
        row=rows[duty['vehicle_id']]
        for a,b in zip(duty['calls'],duty['calls'][1:]):
            inside=a['distance_km'] is not None and b['distance_km'] is not None
            start,duration=a['departure_s'],b['arrival_s']-a['departure_s']
            fleet_ax.broken_barh([(start/60,duration/60)],(row-.28,.56),
                                 facecolors=duty['color'] if inside else '#bdc4ca',edgecolors='none')
            wait=b['departure_s']-b['arrival_s']
            fleet_ax.broken_barh([(b['arrival_s']/60,wait/60)],(row-.28,.56),
                                 facecolors='#faf9f5',edgecolors=duty['color'],linewidth=.6)
            if b['distance_km'] is not None:
                ax.plot([b['arrival_s']/60,b['departure_s']/60],[b['distance_km']]*2,
                        color=duty['color'],lw=2.2)
    ax.set_ylim(-.3,max(s['km'] for s in stations)+.3)
    ax.set_yticks([s['km'] for s in stations],[s['name'] for s in stations])
    fleet_ax.set_yticks(range(len(names)),list(names.values()))
    fleet_ax.set_ylim(len(names)-.5,-.5)
    fleet_ax.set_title('彩色实心：区间内运行；灰色：区间外运行；空心：停站及周转等待',loc='left',fontsize=11)
    for target in (ax,fleet_ax):
        target.set_facecolor('#faf9f5')
        target.set_xlim(start_s/60,end_s/60)
        target.xaxis.set_major_locator(MultipleLocator(5 if short_window else 10))
        target.xaxis.set_minor_locator(MultipleLocator(1))
        target.xaxis.set_major_formatter(FuncFormatter(lambda x,_:format_time(x*60)))
        target.grid(axis='x',which='major',alpha=.3)
        target.spines[['top','right']].set_visible(False)
        for boundary in range(0,int(end_s)+1,int(plan['period_seconds'])):
            if start_s < boundary <= end_s:
                target.axvline(boundary/60,color='#ab3030',ls='--',lw=1.2)
        target.set_xlabel('相对计划起点的累计游戏仿真时间 / 分钟:秒')
    fig.text(.10,.022,'离线计划 · 站台沿用存档配置 · 未绑定游戏启动时刻 · 未下发控制 · 闭塞与站内冲突尚未核验',fontsize=10,color='#59636b')
    fig.savefig(Path(output),dpi=150)
    plt.close(fig)
