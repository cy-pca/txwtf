function txwtf.core.create_root_object(mod_time)
   redis.call(
      "hmset", txwtf.root_id,
      "id", txwtf.root_id,
      "user", 0,
      "group", 0,
      "name", txwtf.root_id,
      "create_time", mod_time,
      "modify_time", mod_time)
end
