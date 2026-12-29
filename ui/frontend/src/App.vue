<script setup>
import { locale, setLocale, t } from './i18n/index.js';
</script>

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
          <span class="brand-sub">{{ t('brandSub') }}</span>
        </span>
      </RouterLink>

      <nav aria-label="Main navigation">
        <RouterLink to="/" exact-active-class="active">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="6" cy="18" r="2.5" />
            <circle cx="18" cy="6" r="2.5" />
            <path d="M8.5 18H13a5 5 0 0 0 5-5V8.5" />
          </svg>
          <span>{{ t('navOverview') }}</span>
        </RouterLink>
        <RouterLink to="/timetable" active-class="active">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <rect x="3" y="4" width="18" height="16" rx="2" />
            <path d="M3 10h18M8 4v16M9 15l4-3 3 2 4-3" />
          </svg>
          <span>{{ t('navTimetable') }}</span>
        </RouterLink>
        <RouterLink to="/ticketing" active-class="active">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M3 7a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2v3a2 2 0 0 0 0 4v3a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-3a2 2 0 0 0 0-4V7z" />
            <path d="M13 5v14" stroke-dasharray="2.5 2.5" />
          </svg>
          <span>{{ t('navTicketing') }}</span>
        </RouterLink>
        <RouterLink to="/about" active-class="active">
          <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <circle cx="12" cy="12" r="9" />
            <path d="M12 16v-4M12 8h.01" />
          </svg>
          <span>{{ t('navAbout') }}</span>
        </RouterLink>
      </nav>

      <div class="nav-foot">
        Transport Fever 2<br>
        {{ t('navFoot') }}
      </div>
    </aside>

    <div class="workspace">
      <header id="frontend-header">
        <div class="header-crumb">
          <span>{{ t('crumbRoot') }}</span>
          <span class="header-sep">/</span>
          <strong>{{ t($route.meta.titleKey || 'navOverview') }}</strong>
        </div>
        <div class="header-right">
          <div class="lang-switch" role="group" aria-label="Language">
            <button :class="{ active: locale === 'zh' }" @click="setLocale('zh')">中</button>
            <button :class="{ active: locale === 'en' }" @click="setLocale('en')">EN</button>
          </div>
          <span class="header-tag" :class="{ interactive: $route.meta.interactive }">
            {{ $route.meta.interactive ? t('interactiveTag') : t('readOnlyTag') }}
          </span>
        </div>
      </header>
      <main id="frontend-content">
        <RouterView />
      </main>
    </div>
  </div>
</template>

<style scoped>
.header-right {
  display: inline-flex;
  align-items: center;
  gap: 10px;
}

.lang-switch {
  display: inline-flex;
  padding: 2px;
  border-radius: 999px;
  border: 1px solid var(--border-subtle, #d6e2de);
  background: var(--bg-subtle, #f2f7f5);
}

.lang-switch button {
  border: 0;
  background: transparent;
  color: var(--text-muted, #5c706a);
  font-size: 12px;
  font-weight: 600;
  padding: 3px 9px;
  border-radius: 999px;
  cursor: pointer;
  line-height: 1.2;
}

.lang-switch button.active {
  background: var(--accent, #0f766e);
  color: #fff;
}

.header-tag.interactive {
  background: var(--accent-soft, #e6f4f2);
  border-color: var(--accent-border, #9ad2cb);
  color: var(--accent, #0f766e);
}
</style>
