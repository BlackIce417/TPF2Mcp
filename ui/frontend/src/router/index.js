import { createRouter, createWebHashHistory } from 'vue-router';

export default createRouter({
  history: createWebHashHistory(),
  routes: [
    { path: '/', component: () => import('../views/OverviewView.vue'), meta: { titleKey: 'navOverview' } },
    { path: '/timetable', component: () => import('../views/TimetableView.vue'), meta: { titleKey: 'navTimetable' } },
    { path: '/ticketing', component: () => import('../views/TicketingView.vue'), meta: { titleKey: 'navTicketing', interactive: true } },
    { path: '/about', component: () => import('../views/AboutView.vue'), meta: { titleKey: 'navAbout' } },
    { path: '/:pathMatch(.*)*', redirect: '/' },
  ],
});
