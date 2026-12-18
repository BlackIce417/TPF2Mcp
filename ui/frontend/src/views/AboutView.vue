<script setup>
import { t } from '../i18n/index.js';
</script>

<template>
  <section id="about-page" class="about-page">
    <p class="eyebrow">TPF2 MCP FRONTEND</p>
    <h1>{{ t('aboutTitle') }}</h1>
    <div class="about-grid">
      <article class="panel about-card">
        <h2>{{ t('aboutDesignTitle') }}</h2>
        <p class="muted">{{ t('aboutDesignBody') }}</p>
      </article>
      <article class="panel about-card">
        <h2>{{ t('aboutDeployTitle') }}</h2>
        <p class="muted">{{ t('aboutDeployBody') }}</p>
      </article>
      <article class="panel about-card">
        <h2>{{ t('aboutApiTitle') }}</h2>
        <p class="muted">{{ t('aboutApiBody') }}</p>
      </article>
    </div>
    <RouterLink class="text-link" to="/">{{ t('aboutBack') }}</RouterLink>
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

@media (max-width: 780px) {
  .about-grid {
    grid-template-columns: 1fr;
  }
}
</style>
