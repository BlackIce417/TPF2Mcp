import { createRouter, createWebHashHistory } from 'vue-router';

export default createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/', component: () => import('../views/OverviewView.vue'), meta: { titleKey: 'navOverview' } },
    { path: '/timetable', component: () => import('../views/TimetableView.vue'), meta: { titleKey: 'navTimetable' } },
    { path: '/about', component: () => import('../views/AboutView.vue'), meta: { titleKey: 'navAbout' } },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
});
