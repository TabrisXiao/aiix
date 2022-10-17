
#include <iostream>

class logger {
    public : 
    enum level{
        eDebug, eTrace
    };
    logger(level lv){log_level = lv;}

    static logger& start(level lv){
        static logger log = logger(lv);
        return log;
    }

    void log( const char* err, level lv){
        if(lv  >= log_level)
        std::cout<<"--log: "<<err<<std::endl;
    }
    void trace(const char* name, const char* err){
        std::string fname = name;
        std::string serr = err;
        serr = "[ "+fname+" ]: "+serr;
        log(serr.c_str(), eTrace);
    }
    void debug(const char* err){
        log(err, eDebug);
    }
    level log_level; 
};

#define log_trace(err) \
    glogger.trace(__func__, err)