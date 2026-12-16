import {createRouter, createWebHashHistory} from 'vue-router';
export default createRouter({history: createWebHashHistory(), routes: [
  {path: '/', component: () => import('../views/OverviewView.vue'), meta: {title: '线路总览'}},
  {path: '/timetable', component: () => import('../views/TimetableView.vue'), meta: {title: '运行图'}},
  {path: '/about', component: () => import('../views/AboutView.vue'), meta: {title: '关于前端'}},
  {path: '/:pathMatch(.*)*', redirect: '/'},
]});
