export default defineNuxtConfig({
  ssr: true,
  runtimeConfig: {
    public: { apiBase: process.env.API_BASE || 'http://localhost:8000', appH5Origin: process.env.APP_H5_ORIGIN || '' },
  },
  css: ['~/assets/css/main.css'],
  app: {
    head: {
      title: '好多星 HowDuoThink · 多想，多星。',
      htmlAttrs: { lang: 'zh-CN' },
      meta: [
        // 阻止 iOS Safari / 微信 WKWebView 在输入框聚焦弹键盘时自动放大视口
        {
          name: 'viewport',
          content: 'width=device-width, initial-scale=1.0, maximum-scale=1.0, minimum-scale=1.0, user-scalable=no',
        },
        { name: 'description', content: '好多星 HowDuoThink —— 多想，多星。How to think. 把真实故障变成一桩桩案件，多想一步，星就多一颗。' },
      ],
      link: [
        { rel: 'icon', type: 'image/x-icon', href: '/favicon.ico' },
        { rel: 'icon', type: 'image/png', sizes: '512x512', href: '/icon-512.png' },
        { rel: 'apple-touch-icon', href: '/icon-512.png' },
      ],
    },
  },
})
