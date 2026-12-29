// launchd 在每小时 :02 和 :32 启动一次 local-rss。PM2 负责执行、日志和两个常驻服务。
// ./main.sh start                安装定时任务并启动服务
// ./main.sh status               查看定时任务和 PM2 状态
// ./main.sh                      手动刷新
// pm2 logs local-rss             查看抓取日志
// pm2 save                       首次安装后保存进程列表，供登录时恢复

module.exports = {
  apps: [
    {
      name: 'local-rss',
      script: './run.sh',
      interpreter: 'bash',
      cwd: __dirname,

      // 设为 '0'，让已有进程重新加载配置时也清除旧的 PM2 定时器。
      cron_restart: '0',
      autorestart: false,
      // 避免把启动 PM2 的终端里的手动接管标志带进定时任务。
      env: { LOCAL_RSS_TAKEOVER: '0' },
      // 停止时留出时间，等 WebBridge 完成当前请求并关闭本轮标签页。
      kill_timeout: 60000,

      // 日志
      time: true,
      merge_logs: true,
      out_file: './logs/pm2-out.log',
      error_file: './logs/pm2-err.log',
    },

    {
      name: 'local-rss-http',
      script: './serve.sh',
      interpreter: 'bash',
      cwd: __dirname,

      // 常驻服务，挂了要拉起来
      autorestart: true,

      env: {
        // 订阅地址的端口 —— 改这里后 `pm2 restart local-rss-http`
        PORT: '8666',
        // 只本机可访问；想让手机/平板订阅改成 '0.0.0.0'
        // （注意：那会把 RSS 暴露给同局域网的所有设备）
        HOST: '127.0.0.1',
      },

      time: true,
      merge_logs: true,
      out_file: './logs/pm2-http-out.log',
      error_file: './logs/pm2-http-err.log',
    },

    {
      name: 'local-rss-hub',
      script: './hub.sh',
      interpreter: 'bash',
      cwd: __dirname,

      // 常驻服务，挂了要拉起来
      autorestart: true,

      env: {
        // WebSub hub 的端口 —— 改这里后 `pm2 restart local-rss-hub`
        HUB_PORT: '8667',
        // 只本机；对 tailnet 暴露靠 `tailscale serve --bg --tcp=8667 8667`
        HUB_HOST: '127.0.0.1',
      },

      time: true,
      merge_logs: true,
      out_file: './logs/pm2-hub-out.log',
      error_file: './logs/pm2-hub-err.log',
    },
  ],
};
