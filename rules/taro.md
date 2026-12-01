# Taro

- 从相关子项目的依赖、构建脚本和配置确认 Taro 版本、React 或 Vue 及实际发布端。沿入口追到各端实现，核对 `process.env.TARO_ENV` 分支、平台文件的同名导出、默认实现和打包配置。
- 对照页面路由、应用配置中的 `pages`、`subPackages`、`tabBar` 与调用方。核对页面注册、分包路径、TabBar 跳转方式、路由参数，以及目标端的返回行为。
- 区分首次加载、页面再次显示、隐藏和卸载。核对 `useLoad`、`useDidShow`、`useDidHide` 或对应生命周期的执行路径，检查重复请求、响应乱序及定时器或事件监听的清理。
- 按实际目标端核对 Taro API、组件属性与事件、浏览器或原生平台对象、权限和错误分支。涉及平台差异时，说明受影响的平台、进入页面的路径和可验证的触发步骤。

参考 [跨平台开发](https://docs.taro.zone/docs/envs)、[全局配置](https://docs.taro.zone/docs/app-config)、[React Hooks](https://docs.taro.zone/docs/hooks/) 和 [Vue Composition APIs](https://docs.taro.zone/docs/composition-api/)。
