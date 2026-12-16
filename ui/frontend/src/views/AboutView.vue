<template>
  <section id="about-page" class="about-page">
    <p class="eyebrow">TPF2 MCP FRONTEND</p>
    <h1>独立铁路调度前端</h1>
    <div class="about-grid">
      <article class="panel about-card">
        <h2>设计原则</h2>
        <p class="muted">
          以素雅、克制、低干扰的制图风格呈现全网物理拓扑与周期运行图，减少视觉噪音，让车站、股道与线路走向一目了然。
        </p>
      </article>
      <article class="panel about-card">
        <h2>开发与部署</h2>
        <p class="muted">
          基于 Vue 3、Vue Router 与 PixiJS 构建，开发时支持热更新；发布前构建静态产物，由本地 HTTP 服务直接提供页面，玩家无需安装 Node.js。
        </p>
      </article>
      <article class="panel about-card">
        <h2>接口与状态</h2>
        <p class="muted">
          前端保持纯只读展示，全部路网与运行图数据经 FastAPI <code>/api/*</code> 获取，不直接触发游戏写操作。
        </p>
      </article>
    </div>
    <RouterLink class="text-link" to="/">← 返回线路总览</RouterLink>
  </section>
</template>

<style scoped>
.about-page {
  max-width: 880px;
}

.about-grid {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 14px;
  margin-top: 20px;
}

.about-card h2 {
  margin: 0 0 10px;
  font-size: 15px;
}

.about-card p {
  margin: 0;
}

.about-card code {
  padding: 2px 6px;
  border-radius: 5px;
  background: var(--bg-subtle);
  color: var(--accent);
  font-size: 12px;
}

@media (max-width: 780px) {
  .about-grid {
    grid-template-columns: 1fr;
  }
}
</style>
