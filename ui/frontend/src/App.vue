<template>
  <div id="frontend-shell" class="shell">
    <aside id="frontend-navigation" class="app-sidebar app-sidebar-l navigation">
      <RouterLink class="brand" to="/">
        <span class="brand-mark" aria-hidden="true">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">
            <path d="M4 15s1-1 4-1 5 2 8 2 4-1 4-1V3s-1 1-4 1-5-2-8-2-4 1-4 1z" />
            <line x1="4" y1="22" x2="4" y2="15" />
          </svg>
        </span>
        <span class="brand-text">
          <span class="brand-title">TPF2 MCP</span>
          <span class="brand-sub">铁路调度台</span>
        </span>
      </RouterLink>

      <nav aria-label="主导航">
        <RouterLink to="/" exact-active-class="active">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="6" cy="18" r="2.5" />
            <circle cx="18" cy="6" r="2.5" />
            <path d="M8.5 18H13a5 5 0 0 0 5-5V8.5" />
          </svg>
          <span>线路总览</span>
        </RouterLink>
        <RouterLink to="/timetable" active-class="active">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <rect x="3" y="4" width="18" height="16" rx="2" />
            <path d="M3 10h18M8 4v16M9 15l4-3 3 2 4-3" />
          </svg>
          <span>运行图</span>
        </RouterLink>
        <RouterLink to="/about" active-class="active">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="12" cy="12" r="9" />
            <path d="M12 16v-4M12 8h.01" />
          </svg>
          <span>关于工作台</span>
        </RouterLink>
      </nav>

      <div class="nav-foot">
        Transport Fever 2<br>
        本地可视化与调度前端
      </div>
    </aside>

    <div class="workspace">
      <header id="frontend-header">
        <div class="header-crumb">
          <span>调度台</span>
          <span class="header-sep">/</span>
          <strong>{{ $route.meta.title }}</strong>
        </div>
        <span class="header-tag">只读视图</span>
      </header>
      <main id="frontend-content">
        <RouterView />
      </main>
    </div>
  </div>
</template>
