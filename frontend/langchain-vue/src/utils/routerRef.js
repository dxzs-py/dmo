/**
 * 无依赖的 router 引用注册表。
 * main.js 在创建 router 后注入，供 store 等非组件模块同步获取，
 * 避免 stores/user → router → stores/user 的静态导入环。
 */
let appRouter = null

export function setAppRouter(router) {
  appRouter = router
}

export function getAppRouter() {
  return appRouter
}
