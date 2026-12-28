CREATE DATABASE IF NOT EXISTS ghost_twitchbot CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE DATABASE IF NOT EXISTS ghost_themarfa_ru CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
CREATE DATABASE IF NOT EXISTS ghost_themarfa_en CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
GRANT ALL PRIVILEGES ON ghost_twitchbot.* TO 'ghost'@'%';
GRANT ALL PRIVILEGES ON ghost_themarfa_ru.* TO 'ghost'@'%';
GRANT ALL PRIVILEGES ON ghost_themarfa_en.* TO 'ghost'@'%';
FLUSH PRIVILEGES;
