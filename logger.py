import logging


def setup_logger(cfg):
    level = getattr(logging, cfg.get('log', 'level', fallback='INFO').upper(), logging.INFO)
    log_file = cfg.get('log', 'file', fallback='log.txt')
    logger = logging.getLogger('ai_answer')
    logger.setLevel(level)
    logger.handlers.clear()

    fmt = logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', '%Y-%m-%d %H:%M:%S')

    fh = logging.FileHandler(log_file, encoding='utf-8')
    fh.setLevel(level)
    fh.setFormatter(fmt)
    logger.addHandler(fh)

    ch = logging.StreamHandler()
    ch.setLevel(level)
    ch.setFormatter(fmt)
    logger.addHandler(ch)
    return logger