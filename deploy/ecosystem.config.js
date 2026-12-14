// 大肥鱼 pm2 配置（WSL / Linux / macOS，需先装 node + pm2）
// 启动： pm2 start ecosystem.config.js
// 守护： pm2 save && pm2 startup
// 查看： pm2 logs bigfish
module.exports = {
  apps: [{
    name: "bigfish",
    script: "main.py",
    interpreter: "python3",
    cwd: "/opt/bigfish",          // 改成你的项目路径
    autorestart: true,
    watch: false,
    max_restarts: 100,
    restart_delay: 3000,
    log_file: "logs/bigfish.log",
    error_file: "logs/bigfish.err.log",
    out_file: "logs/bigfish.out.log",
  }]
};
